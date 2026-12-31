from __future__ import annotations

import json
import os
import queue
import threading
import time
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from corecycler.config.paths import atomic_write, hand_back
from corecycler.engine import detector as kernel
from corecycler.engine.backends.base import Outcome, OutcomeKind
from corecycler.engine.execution import Heartbeat
from corecycler.history.db import CoRead, CorruptSessionError, HistoryError, JournalRow
from corecycler.monitor.frequency import PowerState, cpu_ranges
from corecycler.smu.driver import SHAPER_BAND_NAMES
from corecycler.tuner import telemetry
from corecycler.tuner.held import at_end, boot_values, charge, last_written, may_hold, unproven
from corecycler.tuner.machine.bisect import resolve
from corecycler.tuner.machine.resume import expected_on
from corecycler.tuner.machine.session import (
    CLEARING_PASSES,
    HELD,
    SHAPER,
    co_problem,
    grade,
    left_by_a_sleep,
    setup_problem,
    transition,
)
from corecycler.tuner.machine.types import (
    ALLCORE,
    HELD_STATUSES,
    ONE_CORE_STAGES,
    Abort,
    AllCore,
    Announce,
    AwaitWorker,
    Bands,
    BisectRun,
    Bound,
    CancelSchedule,
    Close,
    CloseDb,
    Commit,
    CoNotHeld,
    ContinuationDue,
    ContinueOnSetup,
    CoreRecord,
    CrashEvidenceRead,
    DatabaseFailed,
    EndUnjudged,
    Evidence,
    FailContext,
    Flow,
    ForgetResident,
    Group,
    Incident,
    InternalError,
    KernelLogRead,
    Klass,
    Lifecycle,
    Live1,
    Load,
    MachineConfig,
    MarkSurvived,
    Mode,
    PauseReason,
    PauseRequest,
    Phase,
    ReadCrashEvidence,
    Report,
    RestartOnSetup,
    Resume,
    RevertAll,
    Schedule,
    SessionState,
    ShaperRefused,
    SmuRefused,
    Split,
    Stage,
    Start,
    StartBoth,
    StartWorker,
    StopWorker,
    Stored,
    Strikes,
    Supersede,
    TestSpec,
    ValidateProfile,
    WorkerReported,
    World,
    WriteCO,
    WriteShaper,
    WriteStockMarker,
)
from corecycler.tuner.orders import Method, RoundCursor
from corecycler.tuner.wording import NO_SHAPER, UNREADABLE, shaper_at_zero, table_words

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from corecycler.history.db import HistoryDB
    from corecycler.tuner.held import Entry


Loss = tuple[int, str]


@dataclass(frozen=True, slots=True)
class BootFacts:
    bios_version: str
    fclk_mhz: float | None
    uclk_mhz: float | None
    mclk_mhz: float | None
    reset_reasons: tuple[str, ...]
    reset_problem: str | None
    igpu: dict


class Hardware(Protocol):
    def read_co(self, core: int) -> int | None: ...
    def write_co(self, core: int, value: int) -> str | None: ...
    def put_back_co(self, core: int, value: int) -> str | None: ...
    def write_shaper(self, bands: Bands) -> str | None: ...
    def put_back_shaper(self, bands: Bands) -> str | None: ...
    def temperature(self) -> float | None: ...
    def power(self) -> PowerState: ...
    def preflight(self) -> tuple[str | None, tuple[str, ...]]: ...
    def revert_problem(self) -> str | None: ...
    def boot_id(self) -> str: ...
    def boot_end(self, boot_id: str) -> kernel.BootEnd: ...
    def boot_facts(self, boot_id: str) -> BootFacts: ...
    def setup(
        self, cpus_of: tuple[tuple[int, tuple[int, ...]], ...], domain_of: tuple[tuple[int, int | None], ...]
    ) -> tuple[tuple[str, str], ...]: ...
    def asleep_seconds(self) -> float: ...
    def harvest(
        self, boot_id: str, since_ns: int | None, next_boot: bool, through_ns: int | None
    ) -> kernel.JournalHarvest: ...


class Runner(Protocol):
    def run(self, spec: TestSpec, stop: threading.Event, sink: Callable[[telemetry.Sample], None]) -> Report: ...


def config_to_json(cfg: MachineConfig) -> dict:
    return {**asdict(cfg), "selected": list(cfg.selected)}


KNOB_TYPES = {"int": (int,), "float": (int, float), "bool": (bool,)}
ALWAYS_GIVEN = ("mode", "method", "selected", "stage_seconds")


def config_from_json(raw: dict) -> MachineConfig:
    if not isinstance(raw, dict):
        raise ValueError("a configuration is a JSON object")
    left_out = [name for name in ALWAYS_GIVEN if name not in raw]
    if left_out:
        raise ValueError(f"a configuration gives {', '.join(left_out)}")
    unknown = sorted(raw.keys() - {f.name for f in fields(MachineConfig)})
    if unknown:
        raise ValueError(f"no setting is named {', '.join(unknown)}")
    cfg = MachineConfig(
        **{
            **raw,
            "mode": Mode(raw["mode"]),
            "method": Method(raw["method"]),
            "selected": tuple(raw["selected"]),
            "stage_seconds": _pairs(raw["stage_seconds"]),
            "starts": _pairs(raw.get("starts", ())),
        }
    )
    wrong = [
        f.name
        for f in fields(MachineConfig)
        if f.type in KNOB_TYPES
        and (
            not isinstance(getattr(cfg, f.name), KNOB_TYPES[f.type])
            or (f.type != "bool" and isinstance(getattr(cfg, f.name), bool))
        )
    ]
    if not all(isinstance(core, int) and not isinstance(core, bool) for core in cfg.selected):
        wrong.append("selected")
    if not all(
        len(pair) == 2 and isinstance(pair[0], str) and isinstance(pair[1], int | float) for pair in cfg.stage_seconds
    ):
        wrong.append("stage_seconds")
    if not all(
        len(pair) == 2 and all(isinstance(n, int) and not isinstance(n, bool) for n in pair) for pair in cfg.starts
    ):
        wrong.append("starts")
    if wrong:
        raise ValueError(f"wrong types for {', '.join(wrong)}")
    return cfg


MHZ_BIN = 100
TEMP_BIN = 5
STEP_CAP_S = 1.0


def coverage(samples: list[dict], ccd_of: dict[int, int | None]) -> dict[int, dict]:
    cells: dict[int, dict[tuple[int, int], float]] = {core: {} for core in ccd_of}
    unreadable = dict.fromkeys(ccd_of, 0.0)
    for sample, following in zip(samples, samples[1:], strict=False):
        if not sample["running"]:
            continue
        seconds = max(0.0, min((following["mono_ns"] - sample["mono_ns"]) / 1e9, STEP_CAP_S))
        clocks = dict(sample["clocks"])
        temps = dict(sample["tccd"])
        for core, ccd in ccd_of.items():
            mhz, temp = clocks.get(core), temps.get(ccd)
            if mhz is None or temp is None:
                unreadable[core] += seconds
                continue
            cell = (int(mhz // MHZ_BIN) * MHZ_BIN, int(temp // TEMP_BIN) * TEMP_BIN)
            cells[core][cell] = cells[core].get(cell, 0.0) + seconds
    return {
        core: {
            "cells": [[mhz, temp, round(seconds, 2)] for (mhz, temp), seconds in sorted(cells[core].items())],
            "unreadable_s": round(unreadable[core], 2),
        }
        for core in ccd_of
    }


MARGIN_SIDES = {Group.PASS: "passes", Group.SILICON: "fails"}


class UnreadableEvidenceError(ValueError):
    pass


def evidence_of(test: dict) -> dict:
    """The kernel evidence an ended test's row holds. One in no shape a build of this tool writes is refused naming
    the test, never read as no evidence."""
    raw = test["evidence_json"]
    try:
        evidence = json.loads(raw)
    except TypeError, ValueError:
        evidence = None
    if not (
        type(evidence) is dict
        and type(evidence.get("records")) is list
        and all(type(record) is dict and type(record.get("core")) is int for record in evidence["records"])
        and type(evidence.get("unblamed_corrected")) is bool
        and type(evidence.get("suspect", "")) is str
    ):
        raise UnreadableEvidenceError(
            f"test {test['id']} has evidence_json {raw!r}, in no shape a build of this tool writes"
        )
    return evidence


def _graded(test: dict, software: tuple[str, ...]) -> str:
    """A one-core test's group read stricter than the machine grades it: a record on the tested core fails it whatever
    the load said, where the machine fails only a pass; an environment verdict with a corrected machine check no
    core is blamed for fails at its first occurrence, where the machine fails it only once it recurs at that core and
    value with no other core showing one; and a suspect fails at its first occurrence unless its session marked its
    outcome software, where the machine fails it only at the second there."""
    evidence = evidence_of(test)
    own = any(record["core"] == test["core"] for record in evidence["records"])
    unblamed = test["verdict"] == Group.ENVIRONMENT and evidence["unblamed_corrected"]
    suspect = test["verdict"] == Group.SUSPECT and evidence.get("suspect", "") not in software
    return Group.SILICON if own or unblamed or suspect else test["verdict"]


def margins(tests: list[dict], software: tuple[str, ...]) -> dict[int, dict]:
    found: dict[int, dict] = {}
    for test in tests:
        if test["stage"] not in ONE_CORE_STAGES:
            continue
        core = found.setdefault(test["core"], {"bins": {}, "open": [], "unrecorded": 0})
        if test["ended_at"] is None:
            core["open"].append(test["value"])
            continue
        side = MARGIN_SIDES.get(_graded(test, software))
        if side is None:
            continue
        record = None if test["coverage_json"] is None else json.loads(test["coverage_json"]).get(str(test["core"]))
        if record is None:
            core["unrecorded"] += 1
            continue
        for mhz, temp, seconds in record["cells"]:
            seen = core["bins"].setdefault(mhz, {"passes": {}, "fails": {}, "temps": set()})
            seen[side][test["value"]] = seen[side].get(test["value"], 0.0) + seconds
            seen["temps"].add(temp)
    return {
        number: {**core, "bins": {mhz: _margin(seen) for mhz, seen in sorted(core["bins"].items())}}
        for number, core in sorted(found.items())
    }


def _margin(seen: dict) -> dict:
    failed = max(seen["fails"], default=None)
    passed = min((value for value in seen["passes"] if failed is None or value > failed), default=None)
    return {
        "passed": passed,
        "passed_s": round(seen["passes"].get(passed, 0.0), 1),
        "failed": failed,
        "failed_s": round(seen["fails"].get(failed, 0.0), 1),
        "deeper": sorted(value for value in seen["passes"] if failed is not None and value <= failed),
        "seconds": round(sum(seen["passes"].values()) + sum(seen["fails"].values()), 1),
        "temp": [min(seen["temps"]), max(seen["temps"]) + TEMP_BIN],
    }


SPLIT_LEFT_AT_ZERO = (
    ("Min and Low", "no load here reaches them, so they wait for one that measures them"),
    ("Medium", "the all-core load runs there, and the CO is its limit"),
    ("High", "no test holds the 4T to 8T load High acts under, so it waits for one that measures it"),
    ("Max at -5 C", "never reached here, only inferred, and a cooler core then runs a shallower offset"),
    ("Max at 90 C", "no single-core test is proven that hot yet, so Both mode's proof reaches it first"),
)


def _clocks(test: dict) -> dict[int, frozenset[int]] | None:
    if test["coverage_json"] is None:
        return None
    return {
        int(core): frozenset(mhz for mhz, _, seconds in record["cells"] if seconds > 0)
        for core, record in json.loads(test["coverage_json"]).items()
    }


def _charged(test: dict, baseline: dict[int, int], software: tuple[str, ...]) -> dict[int, int]:
    """The value each core a test fails was held at. A test that never ended fails every core it held off its
    baseline, and a one-core test also its tested core; an ended one fails the cores its failure names and those
    its machine-check records name, a one-core test also its tested core when it is graded a failure, and any other
    failed test naming no core fails every core it held off its baseline. A test holding or testing a core its session
    does not own is in no shape a build of this tool writes, and is refused naming it."""
    held = dict(json.loads(test["vector_json"]))
    own = {test["core"]: test["value"]} if test["stage"] in ONE_CORE_STAGES else {}
    strangers = sorted((held.keys() | own.keys()) - baseline.keys())
    if strangers:
        raise UnreadableEvidenceError(
            f"test {test['id']} holds or tests cores {strangers}, which its session does not own"
        )
    off = {core: value for core, value in held.items() if value < baseline[core]}
    if test["ended_at"] is None:
        return off | own
    failed = _graded(test, software) == Group.SILICON
    records = {record["core"] for record in json.loads(test["evidence_json"])["records"]}
    charged = {core: held[core] for core in set(json.loads(test["named_json"])) | records if core in held}
    if own:
        return charged | own if failed else charged
    return charged or (off if failed else {})


def split(tests: list[dict], held: Stored) -> Split | str:
    """The CO per core and the one Shaper value Max takes at 50 C, from a completed session the caller has checked
    ran with the Curve Shaper at 0, or why it is refused. A core's CO is the value the session holds after its all-core
    stages. Its single-core limit is its deepest one-core pass with covered seconds that lies shallower than every
    failure charged to it, in any test, whose coverage does not show it ran only at clocks its passes never reached;
    a failure with no coverage counts. The shared value is minus the smallest gap between a core's CO and its limit,
    never above 0, so no core runs Max deeper than its own limit; a core whose CO lies past its limit holds it at 0."""
    session = f"session {held.session_id}"
    if held.status != Lifecycle.COMPLETED:
        return f"{session} is {held.status}, not completed, so its CO is not proven all-core"
    if not held.cores:
        return f"{session} holds no core"
    baseline = dict(held.baseline)
    passes: dict[int, dict[int, frozenset[int]]] = {core: {} for core in baseline}
    charges: list[tuple[int, int, dict, frozenset[int] | None]] = []
    for test in tests:
        clocks = _clocks(test)
        for core, value in _charged(test, baseline, held.software).items():
            charges.append((core, value, test, None if clocks is None else clocks.get(core)))
        own = None if clocks is None else clocks.get(test["core"])
        if (
            test["stage"] in ONE_CORE_STAGES
            and test["ended_at"] is not None
            and own
            and _graded(test, held.software) == Group.PASS
        ):
            seen = passes[test["core"]]
            seen[test["value"]] = seen.get(test["value"], frozenset()) | own
    limits: dict[int, int] = {}
    bounds: dict[int, Bound] = {}
    for record in held.cores:
        reached = frozenset().union(*passes[record.core].values())
        counted = [
            (value, test)
            for core, value, test, clocks in charges
            if core == record.core and (not clocks or clocks & reached)
        ]
        floor = max((value for value, _ in counted), default=None)
        limit = _deepest_above(passes[record.core], floor)
        if limit is None:
            return (
                f"core {record.core} has no single-core pass with covered seconds shallower than every failure"
                " charged to it"
            )
        limits[record.core] = limit
        if floor is not None:
            test = next(test for value, test in counted if value == floor)
            bounds[record.core] = Bound(floor, test["id"], test["stage"])
    gaps = {record.core: record.value - limits[record.core] for record in held.cores}
    gap = min(gaps.values())
    shared = min(0, -gap)
    return Split(
        co=tuple((record.core, record.value) for record in held.cores),
        limits=tuple(limits.items()),
        bounds=tuple(bounds.items()),
        past=tuple(core for core, each in gaps.items() if each < 0),
        shaper=tuple((band, (0, shared, 0) if band == "Max" else (0, 0, 0)) for band in SHAPER_BAND_NAMES),
        binding=tuple(core for core, each in gaps.items() if each == gap),
        gap=gap,
    )


def _deepest_above(passes: Iterable[int], failed: int | None) -> int | None:
    return min((value for value in passes if failed is None or value > failed), default=None)


def split_of(db: HistoryDB, held: Stored) -> Split | str:
    session = f"session {held.session_id}"
    shaper = dict(held.setup).get("curve_shaper")
    continued = next(
        (
            record.parent_session_id
            for record in db.list_machine_sessions()
            if record.id == held.session_id and record.origin == "continue"
        ),
        None,
    )
    if held.config.mode is not Mode.CO:
        return f"{session} ran in {held.config.mode.value} mode, so its offsets are not the CO alone"
    if not shaper_at_zero(shaper):
        return (
            f"{session} ran with the Curve Shaper {shaper or 'not recorded'},"
            " so its offsets are not the whole offset and no split is read from them"
        )
    if continued is not None:
        return f"{session} continues session {continued}, so its own tests do not hold every value it carries"
    if shaper == NO_SHAPER:
        return f"{session} ran on a CPU without a Curve Shaper, so there is no Shaper to split into"
    try:
        return split(db.list_tuner_tests(held.session_id), held)
    except UnreadableEvidenceError as exc:
        return f"{session} could not be read: {exc}"


def peaks(samples: list[dict]) -> dict[int, float]:
    highest: dict[int, float] = {}
    for sample in samples:
        for core, mhz in sample["clocks"]:
            if mhz is not None and mhz > highest.get(core, 0.0):
                highest[core] = mhz
    return dict(sorted(highest.items()))


def own_peaks(tests: list[dict]) -> list[dict]:
    highest: dict[tuple[int, float | None, str | None], float] = {}
    for test in tests:
        if test["stage"] not in ONE_CORE_STAGES or test["peaks_json"] is None:
            continue
        mhz = json.loads(test["peaks_json"]).get(str(test["core"]))
        if mhz is None:
            continue
        power = {} if test["power_json"] is None else json.loads(test["power_json"])
        key = (test["core"], _own_ceiling(power, json.loads(test["cpus_json"])), power.get("boost"))
        highest[key] = max(mhz, highest.get(key, mhz))
    return [
        {"core": core, "cap_mhz": cap, "boost": boost, "mhz": mhz}
        for (core, cap, boost), mhz in sorted(highest.items(), key=lambda item: item[0][0])
    ]


def _own_ceiling(power: dict, cpus: list[int]) -> float | None:
    if "ceilings" not in power:
        return power["max_mhz"] if "split" in power else None
    read = dict(power["ceilings"])
    own = [read.get(cpu) for cpu in cpus]
    return max(own) if own and None not in own else None


def _stored_from_row(row: tuple[str, str, int | None, str | None], session_id: int) -> Stored:
    return replace(stored_from_json(json.loads(row[0]), continued=row[3] == "continue"), session_id=session_id)


UNREADABLE_STORED = (AttributeError, LookupError, TypeError, ValueError)


def load_stored(db: HistoryDB, session_id: int) -> tuple[tuple[Stored, str, int | None] | None, str | None]:
    row = db.load_machine_session(session_id)
    if row is None:
        return None, None
    try:
        return (_stored_from_row(row, session_id), row[1], row[2]), None
    except UNREADABLE_STORED as exc:
        return None, f"session {session_id} could not be read: {exc!r}"


def read_stored(db: HistoryDB, session_id: int) -> tuple[Stored, None] | tuple[None, str]:
    loaded, unread = load_stored(db, session_id)
    if loaded is None:
        return None, unread or f"session {session_id} is not stored"
    return loaded[0], None


def _pairs(raw) -> tuple:
    return tuple(tuple(item) for item in raw)


def _groups(raw) -> tuple[tuple[int, ...], ...]:
    return tuple(tuple(group) for group in raw)


BISECT_ENTRIES = frozenset({Stage.LIVE1, Stage.MEMORY, Stage.STEADY, Stage.TRANSIENT, Stage.ENDURANCE, Stage.SOAK})
BISECT_GROUPS = "groups of the universe's cores, each in ascending order"


def _ascending(group: tuple, cores: tuple[int, ...]) -> bool:
    """Each member an int among cores and above the one before it; True equals 1 but names no core."""
    return all(type(core) is int and core in cores for core in group) and group == tuple(sorted(set(group)))


def _bisect_from_json(raw: dict | None, owned: tuple[int, ...]) -> BisectRun | None:
    """A stored bisection reads back exactly, or is refused naming the first field holding what begin and record never
    write: a value of the wrong type, a core outside the owned cores or the universe, a group recorded twice, a child
    not inside its parent or neither recorded nor queued, nothing left to test, or a replay of a group that is no failed
    leaf; so no relation among its own fields makes the state machine raise later or skip a group it owes. The leaves
    are read only once every field holds what it should."""
    if raw is None:
        return None
    entry = Stage(raw["entry"])
    run = BisectRun(
        entry=entry,
        lane=raw["lane"],
        klass=Klass(raw["klass"]),
        universe=tuple(raw["universe"]),
        values=_pairs(raw["values"]),
        queue=_groups(raw["queue"]),
        results=tuple((tuple(group), passed) for group, passed in raw["results"]),
        parents=tuple((tuple(child), tuple(parent)) for child, parent in raw["parents"]),
        rerun=None if raw["rerun"] is None else tuple(raw["rerun"]),
        quick=_quick_from_json(raw, entry),
    )
    universe = run.universe
    cores = tuple(core for core, _ in run.values)
    recorded = tuple(group for group, _ in run.results)
    rules = (
        ("entry", entry in BISECT_ENTRIES, "a stage a bisection begins in"),
        ("lane", type(run.lane) is int and run.lane in owned, f"one of the owned cores {list(owned)}"),
        (
            "universe",
            bool(universe) and _ascending(universe, owned),
            f"one or more of the owned cores {list(owned)} in ascending order",
        ),
        (
            "values",
            _ascending(cores, universe)
            and len(cores) == len(universe)
            and all(type(value) is int and value < 0 for _, value in run.values),
            "a value below 0 for each core of the universe in order",
        ),
        ("queue", all(_ascending(group, universe) for group in run.queue), BISECT_GROUPS),
        (
            "results",
            all(_ascending(group, universe) and type(passed) is bool for group, passed in run.results)
            and len(set(recorded)) == len(recorded),
            f"{BISECT_GROUPS}, each recorded once and passed true or false",
        ),
        (
            "parents",
            all(
                _ascending(child, universe)
                and _ascending(parent, universe)
                and set(child) < set(parent)
                and (child in recorded or child in run.queue)
                for child, parent in run.parents
            ),
            f"pairs of {BISECT_GROUPS}, each child inside its parent and recorded or queued",
        ),
        (
            "rerun",
            bool(run.queue) if run.rerun is None else _ascending(run.rerun, universe),
            "a group of the universe's cores in ascending order, or null while a group is queued",
        ),
    )
    for name, kept, rule in rules:
        if not kept:
            raise ValueError(f"the stored bisect's {name} is {raw[name]!r}, not {rule}")
    leaves = resolve(run)
    if run.rerun is not None and run.rerun not in leaves:
        listed = [list(leaf) for leaf in leaves]
        raise ValueError(f"the stored bisect's rerun is {raw['rerun']!r}, not one of its failed leaves {listed}")
    return run


def _quick_from_json(raw: dict, entry: Stage) -> bool:
    """A run stored without quick ran its smaller groups quick exactly when its entry was STEADY or ENDURANCE."""
    if "quick" not in raw:
        return entry in (Stage.STEADY, Stage.ENDURANCE)
    quick = raw["quick"]
    if not isinstance(quick, bool):
        raise ValueError(f"the stored bisect's quick is {quick!r}, not true or false")
    return quick


RETIRED_ALLCORE = frozenset({"t_types", "t_busy", "co_delta", "rung", "item"})


def _allcore_from_json(raw: dict | None) -> AllCore | None:
    if raw is None:
        return None
    kept = {name: value for name, value in raw.items() if name not in RETIRED_ALLCORE}
    return AllCore(**{**kept, "floors": _pairs(kept["floors"]), "frozen": tuple(kept["frozen"])})


def _live1_from_json(raw: dict) -> Live1:
    back = raw["back"]
    return Live1(raw["index"], tuple(raw["requeue"]), raw["solo"], None if back is None else Stage(back))


def _one_off_from_json(raw: list | None) -> tuple[Stage, tuple[tuple[int, int], ...]] | None:
    if raw is None:
        return None
    stage, held = raw
    return Stage(stage), _pairs(held)


def _unreplayed_from_json(raw: dict, cfg: MachineConfig) -> tuple[Stage, ...]:
    """A flow stored before the record existed owes no replay. An earlier build stored finalize for a validation that
    died in FINALIZE, which runs no test; it reads as LIVE1, what a dead boot there owes now."""
    stored = raw.get("unreplayed", [])
    malformed = f"the stored flow's unreplayed is {stored!r}, not a list of stages"
    if not isinstance(stored, list | tuple):
        raise ValueError(malformed)
    try:
        stages = tuple(Stage(stage) for stage in stored)
    except ValueError as exc:
        raise ValueError(malformed) from exc
    owed = tuple(Stage.LIVE1 if stage is Stage.FINALIZE else stage for stage in stages)
    if owed and raw["validating"] is None:
        raise ValueError(f"the stored flow's unreplayed is {stored!r}, but the flow validates no values")
    both = cfg.mode is Mode.BOTH
    switches = (
        (Stage.STEADY, both),
        (Stage.TRANSIENT, both),
        (Stage.ENDURANCE, cfg.endurance),
        (Stage.MEMORY, cfg.memory),
        (Stage.SOAK, cfg.soak),
    )
    replayed = (Stage.LIVE1, *(stage for stage, on in switches if on))
    unrun = next((stage for stage in owed if stage not in replayed), None)
    if unrun is not None:
        names = ", ".join(stage.value for stage in replayed)
        raise ValueError(f"the stored flow's unreplayed is {stored!r}: a validation replays only {names}, not {unrun}")
    return owed


WRITTEN_VECTOR = "giving cores {} an integer value at or below 0, one of them below 0"


def _owned_vector(written, owned: tuple[int, ...]) -> tuple[tuple[int, int], ...]:
    vector = tuple((core, value) for core, value in written)
    if (
        tuple(core for core, _ in vector) != owned
        or any(type(core) is not int or type(value) is not int or value > 0 for core, value in vector)
        or not any(value for _, value in vector)
    ):
        raise ValueError(written)
    return vector


def _vectors_from_json(raw: dict, name: str, owned: tuple[int, ...]) -> tuple[tuple[tuple[int, int], ...], ...]:
    stored = raw.get(name, [])
    try:
        return tuple(_owned_vector(vector, owned) for vector in stored)
    except (TypeError, ValueError) as exc:
        each = WRITTEN_VECTOR.format(list(owned))
        raise ValueError(f"the stored session's {name} is {stored!r}, not a list of vectors each {each}") from exc


def _remembered_from_json(raw: dict, baseline: tuple[tuple[int, int], ...]) -> tuple:
    """A session stored before a record existed remembers no failed vector, has none cleared, none a re-test may
    still clear and no clean pass toward clearing one; a value the session could not have written refuses it naming
    the record (D117, D118)."""
    owned = tuple(core for core, _ in baseline)
    failed = _vectors_from_json(raw, "failed_vectors", owned)
    if len(set(failed)) < len(failed):
        raise ValueError(f"the stored session's failed_vectors is {raw['failed_vectors']!r}: each vector is named once")
    cleared = _vectors_from_json(raw, "cleared_vectors", owned)
    if len(set(cleared)) < len(cleared) or not set(cleared) <= set(failed):
        raise ValueError(
            f"the stored session's cleared_vectors is {raw['cleared_vectors']!r}: each must be a remembered failed "
            "vector, named once"
        )
    written = raw.get("clearable_vector")
    passes = raw.get("clearable_passes", 0)
    if type(passes) is not int or not 0 <= passes < CLEARING_PASSES or (passes and written is None):
        raise ValueError(
            f"the stored session's clearable_passes is {passes!r}, not a count below {CLEARING_PASSES} of clean "
            "passes at a clearable vector"
        )
    if written is None:
        return failed, cleared, None, 0
    try:
        clearable = _owned_vector(written, owned)
    except (TypeError, ValueError) as exc:
        each = WRITTEN_VECTOR.format(list(owned))
        raise ValueError(f"the stored session's clearable_vector is {written!r}, not null or a vector {each}") from exc
    if clearable not in failed or clearable in cleared:
        raise ValueError(
            f"the stored session's clearable_vector is {written!r}, not a remembered failed vector still uncleared"
        )
    return failed, cleared, clearable, passes


SUSPECT_OUTCOMES = frozenset(outcome.value for outcome in Outcome if outcome.kind is OutcomeKind.SUSPECT)


def _struck_at(written, owned: tuple[int, ...]) -> tuple[tuple[int, int], ...]:
    where = tuple((core, value) for core, value in written)
    cores = tuple(core for core, _ in where)
    if (cores != owned and (len(cores) != 1 or cores[0] not in owned)) or any(
        type(core) is not int or type(value) is not int or value > 0 for core, value in where
    ):
        raise ValueError(written)
    return where


def _strikes_from_json(written, owned: tuple[int, ...]) -> Strikes:
    strikes = tuple((outcome, _struck_at(where, owned)) for outcome, where in written)
    if any(outcome not in SUSPECT_OUTCOMES for outcome, _ in strikes) or len(set(strikes)) < len(strikes):
        raise ValueError(written)
    return strikes


def _software_from_json(written) -> tuple[str, ...]:
    if (
        not isinstance(written, list | tuple)
        or len(set(written)) < len(written)
        or not set(written) <= SUSPECT_OUTCOMES
    ):
        raise ValueError(written)
    return tuple(written)


def _suspicion_from_json(raw: dict, owned: tuple[int, ...]) -> tuple[Strikes, tuple[str, ...]]:
    """A session stored before the two-strike rule struck nothing and marked no suspect software; a value the session
    could not have written refuses it naming the record."""
    strikes, software = raw.get("strikes", []), raw.get("software", [])
    try:
        struck = _strikes_from_json(strikes, owned)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"the stored session's strikes is {strikes!r}, not a list of a suspect outcome each with the core and "
            f"value or the vector of cores {list(owned)} it struck, each integer value at or below 0, named once"
        ) from exc
    try:
        marked = _software_from_json(software)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"the stored session's software is {software!r}, not a list of suspect outcomes, each named once"
        ) from exc
    return struck, marked


def _flow_from_json(raw: dict | None, continued: bool, cfg: MachineConfig) -> Flow | None:
    if raw is None:
        return None
    live = raw["live1"]
    return Flow(
        stage=Stage(raw["stage"]),
        klass=Klass(raw["klass"]),
        cursor=RoundCursor(**raw["cursor"]),
        owed=raw["owed"],
        last_core=raw["last_core"],
        applied=raw["applied"],
        dirty=raw["dirty"],
        live1=None if live is None else _live1_from_json(live),
        bisect=_bisect_from_json(raw["bisect"], cfg.selected),
        q5=tuple(((key[0], key[1]), count) for key, count in raw["q5"]),
        q5_others=tuple(raw["q5_others"]),
        allcore=_allcore_from_json(raw["allcore"]),
        validating=None if raw["validating"] is None else _pairs(raw["validating"]),
        one_off=_one_off_from_json(raw.get("one_off")),
        carried=raw.get("carried", continued),
        unreplayed=_unreplayed_from_json(raw, cfg),
        split_of=raw.get("split_of"),
    )


def stored_to_json(st: Stored) -> dict:
    out = asdict(st)
    out["config"] = config_to_json(st.config)
    return out


def stored_from_json(raw: dict, *, continued: bool) -> Stored:
    baseline = _pairs(raw["baseline"])
    # why: a session stored before the setting left the values that passed on the cores
    config = config_from_json({"safety_margin": 0, **raw["config"]})
    failed, cleared, clearable, passes = _remembered_from_json(raw, baseline)
    strikes, software = _suspicion_from_json(raw, tuple(core for core, _ in baseline))
    cores = tuple(CoreRecord(**{**core, "phase": Phase(core["phase"])}) for core in raw["cores"])
    for rec in cores:
        if type(rec.value) is not int or not rec.inside(rec.value, config.max_offset):
            raise ValueError(
                f"the stored core {rec.core}'s value is {rec.value!r}, not an integer in {config.max_offset}..0 "
                f"above its fail bound {rec.fb}"
            )
    return Stored(
        session_id=raw["session_id"],
        status=raw["status"],
        config=config,
        seed=raw["seed"],
        baseline=baseline,
        cores=cores,
        flow=_flow_from_json(raw["flow"], continued, config),
        resume_streak=raw["resume_streak"],
        incidents=_incidents(raw["incidents"]),
        power=tuple((name, value) for name, value in raw["power"]),
        setup=tuple((name, value) for name, value in raw["setup"]),
        base_co=tuple((core, value) for core, value in raw["base_co"]),
        failed_vectors=failed,
        cleared_vectors=cleared,
        clearable_vector=clearable,
        clearable_passes=passes,
        shaper=tuple((name, tuple(points)) for name, points in raw.get("shaper", ())),
        strikes=strikes,
        software=software,
    )


def _incidents(raw: list[str] | int) -> tuple[Incident, ...]:
    if not isinstance(raw, int):
        return tuple(Incident(kind) for kind in raw)
    if raw < 0:
        raise ValueError(f"the stored incidents count {raw} is negative")
    return (Incident.UNRECORDED,) * raw


@dataclass(frozen=True, slots=True)
class Identity:
    bios_version: str
    cpu_model: str
    context_id: int | None


PASSED_SAMPLES_KEPT_DAYS = 30
MARKER_ROOM_BYTES = 4 * 16_384
SLEEP_GAP_S = 1.0
LEFT_AS_IT_IS = (
    "left as it is, the tuner writes back only what still holds its own value; a resume takes it back only when told to"
)
TOLD_BY_FLAG = ", with --take-back"
SHAPER_LEFT = "left as it is, the tuner writes back only a table that is still its own"
MARKER_SHAPES = (
    frozenset({"boot"}),
    frozenset({"boot", "mono_ns", "cores"}),
    frozenset({"boot", "session", "mono_ns", "cores"}),
    frozenset({"boot", "session", "mono_ns", "cores", "no_failure"}),
)


class StockMarkerError(HistoryError):
    pass


def sent_to_stock(session: int, boot: str, mono_ns: int, cores: Iterable[int]) -> list[JournalRow]:
    """The writes of 0 a database that takes none leaves unjournaled, as the rows it would hold of them."""
    return [JournalRow(0, session, core, 0, boot, mono_ns, True, True, False, "") for core in cores]


class Store:
    def __init__(self, db: HistoryDB, root: Path, identity: Identity) -> None:
        self.db = db
        self.root = root
        self.marker_room = root / "stock-marker.room"
        self.identity = identity
        self.retracted: dict[tuple[int, int], int] = {}
        self.unwritten_row: int | None = None
        self.unwritten: list[dict] = []
        root.mkdir(parents=True, exist_ok=True)
        hand_back(root)

    def prune_passed_samples(self) -> None:
        kept_from = datetime.now(UTC) - timedelta(days=PASSED_SAMPLES_KEPT_DAYS)
        self.db.prune_tuner_samples(Group.PASS.value, kept_from.isoformat())

    def new_session_id(self) -> int:
        return self.db.next_tuner_session_id()

    def held_session(self) -> tuple[int, str] | None:
        stored = self.db.list_machine_sessions()
        return next(((each.id, each.status) for each in stored if each.status in HELD_STATUSES), None)

    def newest(self) -> tuple[Stored | None, int | None]:
        newest = self.db.list_machine_sessions(limit=1)  # equivalent-mutant(change constant): only the first is read
        if not newest:
            return None, None
        stored, _ = read_stored(self.db, newest[0].id)
        return (None, newest[0].id) if stored is None else (stored, None)

    def completed(self) -> tuple[tuple[Stored, ...], str | None]:
        found: list[Stored] = []
        for session in self.db.list_machine_sessions():
            if session.status != "completed":
                continue
            stored, unread = read_stored(self.db, session.id)
            if stored is None:
                return tuple(found), unread
            found.append(stored)
        return tuple(found), None

    def save(
        self,
        st: Stored,
        boot: str,
        kernel_read_ns: int | None = None,
        entries: tuple[Entry, ...] = (),
        parent: int | None = None,
        opens: tuple[int, TestSpec, PowerState] | None = None,
    ) -> int | None:
        """The row of the test it opens, if it opens one."""
        row = None
        tightened = {
            (st.session_id, r.core): r.fb
            for r in st.cores
            if r.fb is not None and self.retracted.get((st.session_id, r.core)) != r.fb
        }
        with self.db.transaction():
            self._write(st, boot, tightened)
            if parent is not None:
                self.db.link_session(st.session_id, parent, Mode.BOTH.value)
            if kernel_read_ns is not None:
                self.db.set_kernel_read(st.session_id, kernel_read_ns)
            self.db.insert_co_entries(st.session_id, boot, entries)
            if opens is not None:
                token, spec, power = opens
                row = self.test_started(st.session_id, token, spec, boot, power)
        self.retracted.update(tightened)
        return row

    def end_unjudged(self, session_id: int, boot: str, entries: tuple[Entry, ...]) -> None:
        with self.db.transaction():
            self.db.abort_held_session(session_id)
            self.db.insert_co_entries(session_id, boot, entries)

    def supersede(
        self,
        parent: Stored,
        child: Stored,
        origin: str,
        boot: str,
        entries: tuple[Entry, ...],
    ) -> None:
        proven = self.db.journal_proven_values(parent.session_id, -1) if origin == "continue" else {}
        with self.db.transaction():
            self._write(parent, boot, {})
            self._write(child, boot, {})
            self.db.insert_co_entries(parent.session_id, boot, entries)
            self.db.link_session(child.session_id, parent.session_id, origin)
            self.db.journal_inherit(child.session_id, proven)
            self.db.insert_tuner_event(
                parent.session_id, f"superseded by session {child.session_id} ({origin})", boot, "superseded"
            )

    def _write(self, st: Stored, boot: str, tightened: dict[tuple[int, int], int]) -> None:
        self.db.save_machine_session(
            st.session_id,
            status=st.status,
            config_json=json.dumps(config_to_json(st.config)),
            machine_json=json.dumps(stored_to_json(st)),
            boot_id=boot,
            bios_version=self.identity.bios_version,
            cpu_model=self.identity.cpu_model,
            context_id=self.identity.context_id,
        )
        for (session, core), fb in tightened.items():
            self.db.journal_retract(session, core, fb, -1)

    def load(self, session_id: int) -> tuple[tuple[Stored, str, int | None] | None, str | None]:
        return load_stored(self.db, session_id)

    def test_started(self, session_id: int, token: int, spec: TestSpec, boot: str, power: PowerState) -> int:
        return self.db.insert_tuner_test(
            session_id,
            boot,
            token,
            spec.stage.value,
            None if spec.load is None else spec.load.value,
            spec.klass.value,
            spec.core,
            spec.value,
            json.dumps(spec.vector),
            json.dumps(spec.cpus),
            spec.seconds,
            json.dumps(asdict(power)),
        )

    def mark_survived(self, session_id: int, boot: str, exclude: tuple[int, ...]) -> None:
        self.db.journal_mark_survived(session_id, boot_id=boot, exclude_cores=exclude)

    def test_returned(self, boot: str, row: int, report: Report, ccd_of: dict[int, int | None]) -> Loss | None:
        faults = report.program_faults
        evidence = {
            "records": [asdict(e) for e in report.evidence],
            "unblamed_corrected": report.unblamed_corrected,
            "program_faults": None
            if faults is None
            else {
                "started_ns": faults.started_ns,
                "started_clock": "CLOCK_MONOTONIC",
                "faults": [asdict(fault) for fault in faults.kept],
                "dropped": faults.dropped,
            },
            "suspect": report.suspect,
        }
        lost = self.write_block()
        samples = self.db.tuner_test_samples(row)
        self.db.end_tuner_test(
            row,
            report.group.value,
            report.seconds,
            json.dumps(report.named),
            None if report.context is None else json.dumps(asdict(report.context)),
            json.dumps(evidence),
            report.detail,
            json.dumps(report.speeds),
            report.output,
            peaks_json=None if lost is not None else json.dumps(peaks(samples)),
            coverage_json=None if lost is not None else json.dumps(coverage(samples, ccd_of)),
        )
        self.db.checkpoint()
        return lost

    def boot_seen(self, boot: str, facts: BootFacts) -> None:
        self.db.insert_tuner_boot(
            boot,
            facts.bios_version,
            facts.fclk_mhz,
            facts.uclk_mhz,
            facts.mclk_mhz,
            json.dumps({"lines": list(facts.reset_reasons), "problem": facts.reset_problem}),
            json.dumps(facts.igpu),
        )

    def journal_rows(self, session_id: int, boot: str) -> list[JournalRow]:
        return self.db.journal_rows(session_id, boot)

    def reads(self, boot: str, session_id: int | None = None) -> list[CoRead]:
        return self.db.co_reads(boot, session_id)

    def boot_journal(self, boot: str) -> list[JournalRow]:
        return self.db.boot_co_journal(boot)

    def first_writes(self, boot: str) -> dict[int, int]:
        """When a record first shows the tuner wrote each core in a boot, by a CO journal row or the stock marker of
        any session."""
        marked = {row.core_id: row.mono_ns for row in self.marked_rows(boot)}
        return {**marked, **self.db.first_co_writes(boot)}

    def marked_rows(self, boot: str) -> list[JournalRow]:
        """The cores the stock marker of a boot says were sent to stock, as the journal rows no database took."""
        marker = self._marker()
        if marker is None or marker["boot"] != boot or "mono_ns" not in marker:
            return []
        return sent_to_stock(marker.get("session", 0), boot, marker["mono_ns"], marker["cores"])

    def observed(self, boot: str) -> list[JournalRow | CoRead]:
        return [*self.db.boot_co_journal(boot), *self.db.co_reads(boot), *self.marked_rows(boot)]

    def last_test(self, session_id: int, boot: str) -> dict | None:
        return self.db.last_tuner_test(session_id, boot)

    def taken_over(self, session_id: int, boot: str) -> bool:
        return self.db.journal_taken_over(session_id, boot) is not None

    def sample(self, row: int, sample: telemetry.Sample, durable: bool) -> Loss | None:
        lost = None
        if self.unwritten_row != row:
            lost = self.write_block()
            self.unwritten_row = row
        taken = {
            "mono_ns": sample.mono_ns,
            "running": sample.running,
            "tctl": sample.tctl,
            "clocks": sample.mhz,
            "tccd": sample.tccd,
            "volts": sample.volts,
            "watts": sample.watts,
            "cores": sample.cores,
        }
        self.unwritten.append(taken)
        if len(self.unwritten) >= telemetry.BLOCK:
            return self.write_block()
        if durable and len(self.unwritten) % telemetry.TAIL_GROUP == 0:
            try:
                self.db.insert_tuner_samples(row, self.unwritten[-telemetry.TAIL_GROUP :])
            except HistoryError as exc:
                return row, f"{telemetry.TAIL_GROUP} samples of test {row} could not be kept for a crash: {exc}"
        return lost

    def write_block(self) -> Loss | None:
        if not self.unwritten:
            return None
        row, block = self.unwritten_row, self.unwritten
        self.unwritten = []
        try:
            self.db.insert_tuner_block(row, block)
        except HistoryError as exc:
            return row, f"a block of {len(block)} samples of test {row} could not be written: {exc}"
        return None

    def pack_dead_tail(self, session_id: int, boot: str) -> Loss | None:
        test = self.db.open_tuner_test(session_id, boot)
        if test is None:
            return None
        try:
            self.db.pack_tuner_tail(test["id"])
        except HistoryError as exc:
            return test["id"], f"the samples test {test['id']} left in the last boot could not be packed: {exc}"
        return None

    def test_broken(self, row: int, detail: str) -> Loss | None:
        return self._test_unjudged(row, "internal_error", detail)

    def test_refused(self, row: int, detail: str) -> Loss | None:
        return self._test_unjudged(row, Group.APPARATUS.value, detail)

    def _test_unjudged(self, row: int, verdict: str, detail: str) -> Loss | None:
        evidence = {"records": [], "unblamed_corrected": False}
        lost = self.write_block()
        self.db.end_tuner_test(row, verdict, None, "[]", None, json.dumps(evidence), detail, "[]", "")
        self.db.checkpoint()
        return lost

    def event(self, session_id: int, kind: str, text: str, boot: str) -> None:
        self.db.insert_tuner_event(session_id, text, boot, kind)

    def told(self, session_id: int, kind: str) -> set[str]:
        return self.db.tuner_event_messages(session_id, kind)

    def journal_intent(self, session_id: int, core: int, value: int, boot: str, mono_ns: int) -> int:
        envelope = self.db.journal_envelope(session_id, core)
        survived = value == 0 or (envelope is not None and value >= envelope)
        return self.db.journal_co_intent(session_id, core, value, survived, boot_id=boot, mono_ns=mono_ns)

    def journal_confirm(self, row: int) -> None:
        self.db.journal_confirm(row)

    def keep_marker_room(self) -> None:
        """Hold the room on the disk that write_marker gives up for the stock marker: the database fails most often on
        a full disk, which takes no marker either. It is four blocks of the largest page, the marker's old and new file
        and their directory among them, of bytes no file system can store in less."""
        self.marker_room.write_bytes(os.urandom(MARKER_ROOM_BYTES))
        hand_back(self.marker_room)

    def write_marker(
        self, boot: str, session_id: int, mono_ns: int, cores: tuple[int, ...], no_failure: bool = False
    ) -> None:
        marker = {"boot": boot, "session": session_id, "mono_ns": mono_ns, "cores": list(cores)}
        if no_failure:
            marker["no_failure"] = True
        self.marker_room.unlink(missing_ok=True)
        atomic_write(self.root / "stock-marker.json", json.dumps(marker))

    def marked(self) -> bool:
        return (self.root / "stock-marker.json").exists()

    def _marker(self) -> dict | None:
        """The stock marker, or None when there is none. A file that cannot be read, or in no shape a build of this
        tool writes by its JSON or its fields, is refused naming it, so nothing reads it as a marker."""
        path = self.root / "stock-marker.json"
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StockMarkerError(f"the stock marker {path} could not be read: {exc}") from exc
        try:
            marker = json.loads(raw)
        except ValueError:
            marker = None
        if not (
            isinstance(marker, dict)
            and set(marker) in MARKER_SHAPES
            and type(marker["boot"]) is str
            and all(type(marker[name]) is int for name in ("session", "mono_ns") if name in marker)
            and type(marker.get("cores", [])) is list
            and all(type(core) is int for core in marker.get("cores", []))
            and marker.get("no_failure", True) is True
        ):
            raise StockMarkerError(
                f"the stock marker {path} holds {raw!r}, in no shape a build of this tool writes; "
                "move the file aside to go on without it"
            )
        return marker

    def _names(self, marker: dict, session_id: int) -> bool:
        if "session" in marker:
            return marker["session"] == session_id
        held = self.held_session()
        rows = self.db.boot_co_journal(marker["boot"])
        last = rows[-1] if rows else None
        wrote_last = held is not None and held[0] == session_id and last is not None and last.session_id == session_id
        return wrote_last and "mono_ns" in marker and last.mono_ns <= marker["mono_ns"]

    def marker_boot(self, session_id: int) -> tuple[str | None, bool]:
        """The boot the stock marker names, and whether it is this session's. A marker an earlier build wrote names no
        session: it is the session's that is held and wrote the CO last in that boot, at or before the marker."""
        marker = self._marker()
        return (None, False) if marker is None else (marker["boot"], self._names(marker, session_id))

    def marked_no_failure(self, session_id: int) -> bool:
        """Whether the stock marker is this session's and says the test in flight when the database fell behind had
        not failed: its worker never started, it was stopped, or its report was a pass or gave no verdict."""
        marker = self._marker()
        return marker is not None and "no_failure" in marker and self._names(marker, session_id)

    def clear_marker(self, *sessions: int) -> None:
        """Delete the stock marker when it names one of these sessions, whose stored state has just landed."""
        marker = self._marker()
        if marker is not None and any(self._names(marker, session) for session in sessions):
            path = self.root / "stock-marker.json"
            try:
                path.unlink()
            except OSError as exc:
                raise StockMarkerError(f"the stock marker {path} could not be deleted: {exc}") from exc


def _context_of(raw: dict) -> FailContext:
    return FailContext(**{**raw, "working": tuple(raw["working"])})


@dataclass(frozen=True, slots=True)
class Sampled:
    token: int
    sample: telemetry.Sample


@dataclass
class _Worker:
    token: int
    stop: threading.Event
    thread: threading.Thread


@dataclass
class LiveRig:
    hardware: Hardware
    runner: Runner
    store: Store
    cpus_of: tuple[tuple[int, tuple[int, ...]], ...]
    domain_of: tuple[tuple[int, int | None], ...]
    physical_ccd_of: tuple[tuple[int, int | None], ...]
    co_range: tuple[int, int] | None
    two_t_problem: str | None = None
    tjmax_c: float | None = None
    say: Callable[[str], None] = print
    clock: Callable[[], float] = time.monotonic
    check_interval_s: int = kernel.MCE_POLL_KERNEL_DEFAULT_S
    heartbeat: Heartbeat = field(default_factory=Heartbeat)
    state: SessionState = field(init=False, default_factory=SessionState)
    resident: dict[int, int | None] = field(init=False, default_factory=dict)
    failure_due: bool = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the flag, and no caller does
        default=False,
    )
    shaper_off: str | None = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the read, and no caller does
        default=None,
    )
    stood: dict[int, int | None] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the values, and no caller does
        default_factory=dict,
    )
    timer: tuple[int, float] | None = field(init=False, default=None)
    worker: _Worker | None = field(init=False, default=None)
    inbox: queue.Queue = field(init=False, default_factory=queue.Queue)
    signals: list = field(init=False, default_factory=list)
    asleep_at_worker_start: float = field(init=False, default=0.0)
    co_at_worker_start: tuple[tuple[int, int | None], ...] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the reads, and no caller does
        default=(),
    )
    shaper_in_doubt: bool = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the doubt, and no caller does
        default=False,
    )
    stored_boot: str | None = field(init=False, default=None)
    stored_read_ns: int | None = field(init=False, default=None)
    read_to: dict[int, int | None] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the points, and no caller does
        default_factory=dict,
    )
    unread_from: dict[int, int | None] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the points, and no caller does
        default_factory=dict,
    )
    lost_rows: set[int] = field(init=False, default_factory=set)
    unstored: dict[int, tuple[Entry, ...]] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the entries, and no caller does
        default_factory=dict,
    )
    stock_sent: dict[int, tuple[int, tuple[int, ...], bool]] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the marked cores, and no caller does
        default_factory=dict,
    )
    test_row: tuple[int, int, TestSpec] | None = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the row, and no caller does
        default=None,
    )
    boot_recorded: bool = field(init=False, default=False)
    marker_kept: bool = field(init=False, default=False)
    refused: str | None = field(init=False, default=None)
    asks: tuple[str, ...] = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the asks, and no caller does
        default=(),
    )
    abort_taken: bool = field(
        init=False,  # equivalent-mutant: init only lets a caller pass the flag, and no caller does
        default=False,
    )
    boot: str = field(init=False)
    setup: tuple[tuple[str, str], ...] = field(init=False)
    power: PowerState = field(init=False, default_factory=PowerState)

    def __post_init__(self) -> None:
        self.boot = self.hardware.boot_id()
        self.read_setup()

    def read_setup(self) -> None:
        self.setup = self.hardware.setup(self.cpus_of, self.domain_of)

    def slept(self) -> bool:
        return self.hardware.asleep_seconds() - self.asleep_at_worker_start > SLEEP_GAP_S

    def world(self) -> World:
        self.power = self.hardware.power()
        return World(
            resident=tuple(sorted(self.resident.items())),
            stood=tuple(sorted(self.stood.items())),
            gap_grew=self.slept(),
            power=self.power.named(),
            setup=self.setup,
            now=self.clock(),
            temperature_c=self.hardware.temperature(),
            cpus_of=self.cpus_of,
            domain_of=self.domain_of,
            two_t_problem=self.two_t_problem,
            tjmax_c=self.tjmax_c,
            co_range=self.co_range,
        )

    def written_by_another(self, acting: SessionState, core: int) -> tuple[int, int] | None:
        """What the core reads unless another program wrote it, and what it reads now, when the two differ and no
        sleep since the last test started can have left what it reads; None when it reads as expected, is unread, or
        nothing says what to expect."""
        expected = self.resident.get(core, self.stood.get(core))
        reads = None if expected is None else self.hardware.read_co(core)
        if reads is None or reads == expected or (self.slept() and left_by_a_sleep(acting, core, reads)):
            return None
        return expected, reads

    def shaper_by_another(self, acting: SessionState, reads: str, own: tuple[Bands, ...]) -> str | None:
        """What the Curve Shaper reads when another program wrote it: none of the tables named, not 0, not unread,
        and not the table the boot set after a sleep since the last test started; None otherwise, and after a write of
        the tuner's own that the CPU refused or stored otherwise, which leaves what stands there its own."""
        if self.shaper_in_doubt or UNREADABLE in reads or shaper_at_zero(reads):
            return None
        if self.slept() and reads == dict(acting.setup).get(SHAPER):
            return None
        return None if reads in map(table_words, own) else reads

    def world_checked(self) -> World:
        refusal, warnings = self.hardware.preflight()
        self.read_setup()
        return replace(self.world(), preflight_refusal=refusal, preflight_warnings=warnings)

    def co_reads(self) -> tuple[tuple[int, int | None], ...]:
        return tuple((core, self.hardware.read_co(core)) for core, _ in self.cpus_of)

    def world_for_start(self) -> World:
        completed, unread = self.store.completed()
        newest, newest_unread = self.store.newest()
        return replace(
            self.world_checked(),
            bios_co=self.co_reads(),
            held_session=self.store.held_session(),
            newest=newest,
            newest_unread=newest_unread,
            completed=completed,
            completed_unread=unread,
        )

    def world_for_resume(self, session_id: int, world: World) -> World:
        loaded, unread = self.store.load(session_id)
        if loaded is None:
            return replace(world, stored_unread=unread)
        stored, self.stored_boot, self.stored_read_ns = loaded
        proven = self.store.db.journal_proven(session_id) if stored.status == "quarantined" else ()
        return replace(world, stored=stored, proven=proven)

    def post(self, event, world: World | None = None) -> None:
        read_to, answering = dict(self.read_to), world
        pending = [event]
        while pending:
            ev = pending.pop(0)
            before = self.state
            if isinstance(ev, Abort):
                self.read_setup()
            result = transition(before, ev, self.world() if answering is None else answering)
            if result.refused is not None:
                self.refused, self.asks = result.refused, result.asks
                for line in result.asks:
                    self.say(f"ask: {line}")
                self.say(f"refused: {result.refused}")
            elif isinstance(ev, Abort):
                self.abort_taken = True
            self.state = result.state
            acting = result.state if result.state.session_id is not None else before
            if not any(isinstance(effect, ReadCrashEvidence) for effect in result.effects):
                answering = None
            follow = self._run(acting, result.effects)
            unstored = isinstance(follow, DatabaseFailed) and follow.unstored
            asked = follow.asked if isinstance(follow, DatabaseFailed) else None
            if unstored and isinstance(ev, CrashEvidenceRead):
                asked = ev.asked
            if asked is not None and not asked.abort:
                # why: a resume reads, then stores, then writes a core, so nothing was written when either failed
                self.state, self.read_to = before, read_to
                if self.failure_due and before.pause is not None and before.pause.reason is PauseReason.DATABASE:
                    self._mark_stock(before.session_id, "that the test in flight failed")
                self._refuse(f"session {asked.session_id} is not resumed, nothing was changed: {follow.error}")
                return
            if follow is not None:
                if unstored and result.state.lifecycle is Lifecycle.COMPLETED:
                    self.state = before
                pending.append(follow)

    def _run(self, acting: SessionState, effects) -> object | None:
        for at, effect in enumerate(effects):
            follow = self._apply(acting, effect)
            if isinstance(follow, DatabaseFailed) and any(isinstance(later, Commit) for later in effects[at + 1 :]):
                return replace(follow, unstored=True)
            if follow is not None:
                return follow
        return None

    def _apply(self, acting: SessionState, effect) -> object | None:
        match effect:
            case WriteCO(core=core, value=value):
                try:
                    row = self._journal(acting, core, value)
                except HistoryError as exc:
                    return DatabaseFailed(f"the CO journal could not be written: {exc}")
                problem = self.hardware.write_co(core, value)
                if problem is not None:
                    self.resident[core] = None
                    return SmuRefused(core, value, problem)
                self.resident[core] = value
                try:
                    self.store.journal_confirm(row)
                except HistoryError as exc:
                    return DatabaseFailed(f"the CO journal could not be confirmed: {exc}")
            case WriteShaper(bands=bands):
                problem = self.hardware.write_shaper(bands)
                self.shaper_in_doubt = problem is not None
                if problem is not None:
                    return ShaperRefused(problem)
                self.read_setup()
            case RevertAll(values=values, journal=journal, asked=asked, shaper=shaper):
                failed: HistoryError | None = None
                refused: list[str] = []
                left: list[str] = []
                read: list[tuple[int, int]] = []
                back: list[int] = []
                for core, value in values:
                    other = None if asked else self.written_by_another(acting, core)
                    if other is not None:
                        left.append(f"core {core} reads {other[1]}, was {other[0]}")
                        read.append((core, other[1]))
                        continue
                    row = None
                    if journal and failed is None:
                        try:
                            row = self._journal(acting, core, value)
                        except HistoryError as exc:
                            failed = exc
                    problem = self.hardware.put_back_co(core, value)
                    self.resident[core] = None if problem else value
                    self.co_at_worker_start = tuple(
                        (c, self.resident[core] if c == core else v) for c, v in self.co_at_worker_start
                    )
                    if problem is not None:
                        refused.append(
                            f"core {core} could not be written back to {value} ({problem}); its value is unknown"
                        )
                        continue
                    back.append(core)
                    if row is not None:
                        try:
                            self.store.journal_confirm(row)
                        except HistoryError as exc:
                            failed = exc
                self._stock_read_back(acting.session_id, tuple(back))
                kept = self._shaper_found(acting, shaper, asked) if shaper else None
                problem = self._shaper_written_back(shaper) if shaper and kept is None else None
                if problem is not None:
                    refused.append(
                        f"the Curve Shaper could not be written back to {table_words(shaper)} ({problem}); "
                        "its bands are unknown"
                    )
                if left:
                    self._note_reads(acting.session_id, tuple(read))
                    told = "; ".join(left)
                    said = f"{told}: {LEFT_AS_IT_IS}"
                    self.say(f"co_left: {said}{TOLD_BY_FLAG}")
                    if journal and failed is None:
                        try:
                            self.store.event(acting.session_id, "co_left", said, self.boot)
                        except HistoryError as exc:
                            return DatabaseFailed(f"the cores left as they are could not be recorded: {exc}")
                if refused:
                    self.say("revert_failed: " + "; ".join(refused))
                    if journal and failed is None:
                        try:
                            self.store.event(acting.session_id, "revert_failed", "; ".join(refused), self.boot)
                        except HistoryError as exc:
                            return DatabaseFailed(f"the failed revert could not be recorded: {exc}")
                if kept is not None:
                    wrote = table_words(acting.shaper)
                    told = f"the Curve Shaper reads {kept}, not the {wrote} the tuner wrote: {SHAPER_LEFT}"
                    self.say(f"shaper_left: {told}")
                    if journal and failed is None:
                        try:
                            self.store.event(acting.session_id, "shaper_left", told, self.boot)
                        except HistoryError as exc:
                            return DatabaseFailed(f"the Curve Shaper left as it is could not be recorded: {exc}")
                if failed is not None:
                    return DatabaseFailed(f"the CO journal failed during a revert: {failed}")
            case StopWorker(token=token):
                if self.worker is not None and self.worker.token == token:
                    self.worker.stop.set()
            case AwaitWorker(token=token, bound_s=bound):
                if self.worker is not None and self.worker.token == token:
                    self.worker.thread.join(bound)
                    if self.worker.thread.is_alive():
                        self.say(f"test {token} did not stop within {bound:g} s; its worker is kept until it ends")
                    else:
                        self.worker = None
                        self.heartbeat.between(self.clock())
            case Commit(stored=st, first=first, parent=parent, opens=opens):
                if opens is not None and not self.boot_recorded:
                    try:
                        self.store.boot_seen(self.boot, self.hardware.boot_facts(self.boot))
                    except HistoryError as exc:
                        return DatabaseFailed(f"this boot's facts could not be written: {exc}", unstored=True)
                    self.boot_recorded = True
                read, entries = self.read_to.get(st.session_id), self.unstored.get(st.session_id, ())
                begun = None if opens is None else (*opens, self.power)
                try:
                    row = self.store.save(st, self.boot, read, entries, parent, begun)
                except HistoryError as exc:
                    return DatabaseFailed(f"the session could not be written: {exc}", first, unstored=True)
                if opens is not None:
                    token, spec = opens
                    self.test_row = (token, row, spec)
                self.stored_boot = self.boot
                self.failure_due = False
                self.read_to.pop(st.session_id, None)
                self.unstored.pop(st.session_id, None)
                unsettled = self._landed(st.session_id)
                if unsettled is not None and opens is not None:
                    self._end_test(
                        opens[0], lambda row: self.store.test_refused(row, f"not started: {unsettled.error}")
                    )
                return unsettled
            case EndUnjudged(session_id=session):
                try:
                    self.store.end_unjudged(session, self.boot, self.unstored.get(session, ()))
                except HistoryError as exc:
                    self._refuse(f"session {session} could not be marked aborted: {exc}")
                    return DatabaseFailed(self.refused, unstored=True)
                self.unstored.pop(session, None)
                return None if self.marker_kept else self._landed(session)
            case Supersede(parent=parent, child=child, origin=origin):
                try:
                    self.store.supersede(parent, child, origin, self.boot, self.unstored.get(parent.session_id, ()))
                except HistoryError as exc:
                    return DatabaseFailed(f"session {parent.session_id} could not be superseded: {exc}", unstored=True)
                self.stored_boot = self.boot
                return self._landed(parent.session_id, child.session_id)
            case StartWorker(token=token, spec=spec):
                self.shaper_off = None
                self.asleep_at_worker_start = self.hardware.asleep_seconds()
                self.co_at_worker_start = self.co_reads()
                read = World(cpus_of=self.cpus_of, co_now=self.co_at_worker_start)
                problem = co_problem(acting, spec.vector, read)
                if problem is not None:
                    reason, detail, cores = problem
                    said = f"not started: {reason.value}: {detail}"
                    failed = self._end_test(token, lambda row: self.store.test_refused(row, said))
                    return failed if failed is not None else CoNotHeld(token, reason, detail, cores, ())
                self._start(token, spec)
            case Schedule(token=token, seconds=seconds):
                self.timer = (token, self.clock() + seconds)
            case CancelSchedule():
                self.timer = None
            case ForgetResident():
                self.stood.update(self.resident)
                self.resident = {}
            case MarkSurvived(exclude=exclude):
                try:
                    self.store.mark_survived(acting.session_id, self.boot, exclude)
                except HistoryError as exc:
                    return DatabaseFailed(f"the survival mark could not be written: {exc}")
            case ReadCrashEvidence(asked=asked):
                return self._crash_evidence(asked)
            case WriteStockMarker(keep=keep):
                self.marker_kept = keep and self.store.marked()
                self.failure_due = self.failure_due or self._failure_marked(acting.session_id)
                self.stock_sent[acting.session_id] = (time.monotonic_ns(), (), False)
                self._mark_stock(acting.session_id, "that the database fell behind")
            case Announce(kind=kind, text=text):
                self.say(f"{kind}: {text}")
                try:
                    self.store.event(acting.session_id, kind, text, self.boot)
                except HistoryError as exc:
                    if kind == "database_failed":
                        self.say(f"the database failure could not be recorded: {exc}")
                    else:
                        return DatabaseFailed(f"the event could not be written: {exc}")
            case CloseDb():
                pass
        return None

    def _failure_marked(self, session: int) -> bool:
        """Whether a stock marker that is already there leaves a failure due. One of this session that does not say
        no test had failed does: the stored state has been behind since it was written, and a later failure in a new
        process saw no test. One that cannot be read does as well, nothing then saying that none failed."""
        try:
            return self.store.marker_boot(session)[1] and not self.store.marked_no_failure(session)
        except HistoryError:
            return True

    def _mark_stock(self, session: int, unknown_to_a_resume: str) -> None:
        """Write the stock marker: the moment this session's database failure sent its cores to stock, the cores read
        back there since, and whether a failure is due."""
        if self.marker_kept:
            return
        stocked, cores, _ = self.stock_sent[session]
        try:
            self.store.write_marker(self.boot, session, stocked, cores, not self.failure_due)
        except OSError as exc:
            self.say(f"the stock marker could not be written, so a resume will not know {unknown_to_a_resume}: {exc}")

    def _stock_read_back(self, session: int, back: tuple[int, ...]) -> None:
        """The write back that follows a new stock marker gives the marker its cores: those written back and read
        back at stock, each a write of 0 at the marker's moment. A core the write back left alone, refused or could
        not read back is named nowhere, so a record there counts against the value the CO journal last holds."""
        sent = self.stock_sent.get(session)
        if sent is None or sent[2]:
            return
        stocked = sent[0]
        self.stock_sent[session] = (stocked, back, True)
        self._note(session, sent_to_stock(session, self.boot, stocked, back))
        self._mark_stock(session, "which cores went to stock")

    def observed(self, boot: str) -> list[JournalRow | CoRead]:
        """What the store holds of a boot's CO, with what this driver read in this boot and has not stored yet."""
        unstored = [entry for entries in self.unstored.values() for entry in entries]
        return [*self.store.observed(boot), *(unstored if boot == self.boot else ())]

    def _note(self, session: int, entries: Iterable[Entry]) -> None:
        """Keep what no database took yet until a store of the session takes it: a refused command drops none."""
        known = self.unstored.get(session, ())
        self.unstored[session] = (*known, *(entry for entry in entries if entry not in known))

    def _note_reads(self, session: int, read: tuple[tuple[int, int | None], ...]) -> None:
        at = time.monotonic_ns()
        self._note(session, [CoRead(core, value, at) for core, value in read if value is not None])

    def _note_marked(self, session: int) -> None:
        """Take over from the stock marker what this session wrote in this boot and no database took."""
        if self.store.marker_boot(session)[1]:
            self._note(session, [replace(row, session_id=session) for row in self.store.marked_rows(self.boot)])

    def _landed(self, *sessions: int) -> DatabaseFailed | None:
        """A session whose state has just been stored is no longer behind it, so a stock marker naming it goes; a store
        in the marker's own boot carried the marker's writes into the session's CO journal in that transaction."""
        try:
            self.store.clear_marker(*sessions)
        except HistoryError as exc:
            return DatabaseFailed(f"the stock marker could not be settled once the session was stored: {exc}")

    def _shaper_found(self, acting: SessionState, base: Bands, asked: bool) -> str | None:
        """The table another program wrote, which a revert nobody asked for leaves. What stood there instead of the
        session's own table is kept for the test in flight, whose report is not judged then; the next test clears it."""
        self.read_setup()
        reads = dict(self.setup)[SHAPER]
        if reads != table_words(acting.shaper):
            self.shaper_off = reads
        return None if asked else self.shaper_by_another(acting, reads, (acting.shaper, base))

    def _shaper_written_back(self, bands: Bands) -> str | None:
        problem = self.hardware.put_back_shaper(bands)
        self.shaper_in_doubt = problem is not None
        self.read_setup()
        return problem

    def _journal(self, acting: SessionState, core: int, value: int) -> int:
        return self.store.journal_intent(acting.session_id, core, value, self.boot, time.monotonic_ns())

    def _end_test(self, token: int, write: Callable[[int], Loss | None]) -> DatabaseFailed | None:
        if self.test_row is None or self.test_row[0] != token:
            return None
        row = self.test_row[1]
        self.test_row = None
        try:
            lost = write(row)
        except HistoryError as exc:
            return DatabaseFailed(f"the test result could not be written: {exc}")
        if lost is not None:
            self._lost_telemetry(self.state.session_id, lost)
        return None

    def _lost_telemetry(self, session_id: int, lost: Loss) -> None:
        row, text = lost
        self.say(f"telemetry_unwritten: {text}")
        if row in self.lost_rows:
            return
        self.lost_rows.add(row)
        try:
            self.store.event(session_id, "telemetry_unwritten", text, self.boot)
        except HistoryError as exc:
            self.say(f"the lost telemetry could not be recorded: {exc}")

    def _crash_evidence(self, asked: Resume) -> CrashEvidenceRead | DatabaseFailed:
        self.read_to.clear()
        now = self.boot
        last = self.stored_boot or now
        same = last == now
        end = None if same else self.hardware.boot_end(last)
        dirty = end is not None and not end.clean
        session = asked.session_id
        try:
            named, owned = self.store.marker_boot(session)
            no_failure = self.store.marked_no_failure(session)
            self._note_marked(session)
            loaded, unread = self.store.load(session)
            if unread is not None:
                return DatabaseFailed(unread, asked=asked)
            rows = self.store.journal_rows(session, last)
            first_writes = self.store.first_writes(now)
            read_now = self.store.reads(now, session)
            here = [*self.store.boot_journal(now), *self.store.marked_rows(now)]
            others = [] if same else [row for row in self.store.boot_journal(last) if row.session_id != session]
            sent = self.store.marked_rows(last) if owned else []
            held = may_hold([*rows, *others, *self.store.reads(last), *sent])
            other = not same and self.store.taken_over(session, last)
            in_flight = None if loaded is None else self._in_flight(loaded[0], last)
            lost = None if same else self.store.pack_dead_tail(session, last)
            told = self.store.told(session, "program_fault")
        except HistoryError as exc:
            return DatabaseFailed(f"the session could not be read back: {exc}", asked=asked)
        if lost is not None:
            self._lost_telemetry(session, lost)
        marker = named if owned else None
        if named in (now, last) and not owned:
            self.say(
                f"the stock marker for boot {named} is not taken as session {session}'s, so this resume does not read "
                "that boot as one whose database fell behind"
            )
        stamps = [row.mono_ns for row in rows if row.mono_ns is not None]
        since = self.stored_read_ns if self.stored_read_ns is not None else min(stamps, default=None)
        through = time.monotonic_ns() if same else None
        harvest = self.hardware.harvest(last, since, not same, through)
        harvested = (*harvest.dead_boot, *harvest.next_boot)
        try:
            observed = self.observed(last) if self._records(harvest.dead_boot) else None
        except HistoryError as exc:
            return DatabaseFailed(f"the session could not be read back: {exc}", asked=asked)
        if same:
            self.read_to[session] = self.unread_from[session] = (
                self._read_up_to(harvest, through) if harvest.problem is None else since
            )
        placed, theirs, shared = self._kernel_evidence(harvest.dead_boot, observed)
        later, _, shared_later = self._kernel_evidence(harvest.next_boot, None)
        evidence, shared = (*placed, *later), shared or shared_later
        co_now = self.co_reads()
        self._note_reads(session, co_now)
        suspects = {core: left.value for core, may in held.items() if (left := unproven(may, session)) is not None}
        ends = {} if same else {core: at_end(may, session) for core, may in held.items()}
        booted = boot_values([*read_now, *self.unstored[session]], first_writes)
        if loaded is not None:
            unstored = (entry for entry in self.unstored[session] if isinstance(entry, JournalRow))
            written = last_written([*here, *unstored], dict(co_now))
            self.stood, self.resident = expected_on(loaded[0], booted, written, same), {}
        return CrashEvidenceRead(
            asked,
            dirty_end=dirty,
            end_unread=end.problem if dirty else None,
            same_boot=same,
            was_running=loaded is not None and loaded[0].status == "running",
            stale_db=marker == (now if same else last),
            no_failure=no_failure,
            other_session_wrote=other,
            shared_uncorrected=shared,
            suspects=tuple(sorted(suspects.items())),
            died_at=tuple(sorted((core, end.value) for core, end in ends.items() if end.value is not None)),
            evidence=evidence,
            kernel_problem=harvest.problem,
            log_due=same and (harvest.problem is not None or harvest.unfinished_from_ns is not None),
            co_now=co_now,
            expected=tuple(sorted(self.stood.items())),
            marked_now=marker == now,
            program_faults=self._untold_faults(harvested, told),
            in_flight=in_flight,
            unowned_at_death=tuple(sorted(core for core, end in ends.items() if end.not_ours)),
            theirs=theirs,
            booted=tuple(sorted(booted.items())),
        )

    def _in_flight(self, st: Stored, boot: str) -> tuple[TestSpec, Report | None] | None:
        """The test the stored state holds in flight, by its row, and the result the row holds of it: a result is
        written before the state that judges it, and the process or the machine can die between the two. The session's
        last row is that test's, since the two were stored together."""
        row = self.store.last_test(st.session_id, boot)
        if row is None or not any(r.in_test for r in st.cores):
            return None
        try:
            vector = tuple((core, value) for core, value in json.loads(row["vector_json"]))
            load = None if row["load"] is None else Load(row["load"])
            spec = TestSpec(
                Klass(row["klass"]),
                row["core"],
                row["value"],
                tuple(json.loads(row["cpus_json"])),
                row["seconds_asked"],
                vector,
                Stage(row["stage"]),
                load,
            )
            if row["verdict"] not in {group.value for group in Group}:
                return spec, None
            said = json.loads(row["evidence_json"])
            context = row["context_json"]
            report = Report(
                Group(row["verdict"]),
                row["seconds_run"] or 0.0,
                tuple(Evidence(r["core"], r["corrected"], r.get("charged")) for r in said["records"]),
                unblamed_corrected=said["unblamed_corrected"],
                context=None if context is None else _context_of(json.loads(context)),
                named=tuple(json.loads(row["named_json"])),
                suspect=said.get("suspect", ""),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise CorruptSessionError(st.session_id, f"the result of its last test: {exc!r}") from exc
        return spec, report

    @staticmethod
    def _untold_faults(harvested, told: set[str]) -> tuple[str, ...]:
        lines = [
            f"{fault.named}, {fault.raw_ts:.1f} s into its boot: {fault.message}"
            for fault in harvested
            if isinstance(fault, kernel.ProgramFault)
        ]
        last = max((index for index, line in enumerate(lines) if line in told), default=-1)
        kept, dropped = kernel.kept_faults(lines[last + 1 :])
        earlier = (f"{dropped} earlier program faults in that kernel log were not recorded",) if dropped else ()
        return (*earlier, *kept)

    def _core_of_cpu(self) -> dict[int, int]:
        return {cpu: core for core, cpus in self.cpus_of for cpu in cpus}

    def _kernel_evidence(
        self, events, rows: list[JournalRow | CoRead] | None
    ) -> tuple[tuple[Evidence, ...], tuple[Evidence, ...], bool]:
        """The records at a value the tool wrote, at stock or at no value the rows can place; then the records at a
        value the tool only read on their core."""
        core_of_cpu = self._core_of_cpu()
        window = self.check_interval_s + kernel.MCE_TIMER_ROUNDING_S
        evidence: list[Evidence] = []
        theirs: list[Evidence] = []
        for e in self._records(events):
            core = core_of_cpu[e.cpu]
            held = None if rows is None else charge(rows, core, kernel.stamp_ns(e.raw_ts), window)
            value = None if held is None else held.value
            (evidence if not value or held.wrote is not None else theirs).append(Evidence(core, e.corrected, value))
        shared = any(
            (
                isinstance(e, kernel.UnblamedMachineCheck)
                or (isinstance(e, kernel.CoreMachineCheck) and e.cpu not in core_of_cpu)
            )
            and not e.corrected
            for e in events
        )
        return tuple(evidence), tuple(theirs), shared

    def _records(self, events) -> list[kernel.CoreMachineCheck]:
        core_of_cpu = self._core_of_cpu()
        return [e for e in events if isinstance(e, kernel.CoreMachineCheck) and e.cpu in core_of_cpu]

    @staticmethod
    def _read_up_to(read: kernel.JournalHarvest, through: int) -> int:
        return through if read.unfinished_from_ns is None else read.unfinished_from_ns - 1

    def _read_unread_log(self, token: int) -> KernelLogRead | DatabaseFailed:
        session = self.state.session_id
        since = self.unread_from.pop(session)
        through = time.monotonic_ns()
        read = self.hardware.harvest(self.boot, since, False, through)
        if read.problem is not None:
            return KernelLogRead(token, problem=read.problem)
        try:
            rows = self.observed(self.boot) if self._records(read.dead_boot) else None
            told = self.store.told(session, "program_fault")
        except HistoryError as exc:
            return DatabaseFailed(f"the CO journal could not be read back: {exc}")
        self.read_to[session] = self._read_up_to(read, through)
        evidence, theirs, _ = self._kernel_evidence(read.dead_boot, rows)
        faults = self._untold_faults(read.dead_boot, told)
        return KernelLogRead(token, evidence, program_faults=faults, theirs=theirs)

    def _start(self, token: int, spec: TestSpec) -> None:
        load = "" if spec.load is None else f" {spec.load.value}"
        if spec.stage in ONE_CORE_STAGES:
            scope = f"core {spec.core} {spec.stage.value} {spec.klass.value}{load} at {spec.value}"
        else:
            scope = f"{spec.stage.value}{load}, cores {', '.join(f'{core} at {value}' for core, value in spec.vector)}"
        where = f"on cpus {cpu_ranges(list(spec.cpus))}" if spec.cpus else "with no cpus loaded"
        self.say(f"test {token}: {scope} for {spec.seconds:g} s {where}")
        stop = threading.Event()

        def work() -> None:
            try:
                report = self.runner.run(spec, stop, lambda sample: self.inbox.put(Sampled(token, sample)))
            except Exception as exc:
                self.inbox.put(InternalError(f"the test runner raised {exc!r}"))
                return
            self.inbox.put(WorkerReported(token, report))

        thread = threading.Thread(target=work, name=f"tuner-test-{token}", daemon=True)
        self.worker = _Worker(token, stop, thread)
        thread.start()

    def step(self, wait: float) -> bool:
        if self.worker is None or not self.worker.thread.is_alive():
            self.heartbeat.between(self.clock())
        if self.signals:
            self.post(self.signals.pop(0))
            return True
        deadline = self.timer[1] if self.timer is not None else None
        timeout = wait if deadline is None else max(0.0, min(wait, deadline - self.clock()))
        try:
            event = self.inbox.get(timeout=timeout)
        except queue.Empty:
            if self.timer is not None and self.clock() >= self.timer[1]:
                token = self.timer[0]
                self.timer = None
                if self.state.session_id in self.unread_from:
                    self.post(self._read_unread_log(token))
                else:
                    self.read_setup()
                    self.post(ContinuationDue(token), replace(self.world(), co_now=self.co_reads()))
                return True
            return False
        if isinstance(event, Sampled):
            if self.test_row is not None and self.test_row[0] == event.token:
                lost = self.store.sample(self.test_row[1], event.sample, self.test_row[2].stage in ALLCORE)
                if lost is not None:
                    self._lost_telemetry(self.state.session_id, lost)
            return True
        failed = None
        not_held = None
        world = None
        if isinstance(event, WorkerReported):
            if self.test_row is not None and self.test_row[0] == event.token:
                self.worker = None
                self.heartbeat.between(self.clock())
                self.read_setup()
                world = self.world()
                event, not_held = self.moved_during(self.slept_through(event), world)
                report = event.report
                self.failure_due = (
                    self.state.lifecycle in HELD and grade(self.state, self.test_row[2], report)[1].failed
                )
                pause = self.state.pause
                if self.failure_due and pause is not None and pause.reason is PauseReason.DATABASE:
                    self._mark_stock(self.state.session_id, "that the test in flight failed")
                detail = f" {report.detail}" if report.detail else ""
                self.say(f"verdict {event.token}: {report.group.value} after {report.seconds:.0f} s{detail}")
                self._show_program_faults(event.token, report.program_faults)
            session, boot = self.state.session_id, self.boot

            def returned(row: int) -> Loss | None:
                lost = self.store.test_returned(boot, row, event.report, dict(self.physical_ccd_of))
                self.read_to[session] = event.report.kernel_read_ns
                return lost

            failed = self._end_test(event.token, returned)
        elif isinstance(event, InternalError) and self.test_row is not None:
            failed = self._end_test(self.test_row[0], lambda row: self.store.test_broken(row, event.error))
        self.post(failed if failed is not None else event if not_held is None else not_held, world)
        if isinstance(event, WorkerReported):
            self.read_to.pop(session, None)
            if event.report.kernel_read_ns is not None:
                self.unread_from[session] = event.report.kernel_read_ns
        return True

    def _show_program_faults(self, token: int, faults: kernel.ProgramFaults | None) -> None:
        if faults is None:
            return
        if faults.dropped:
            self.say(f"program_fault: {faults.dropped} earlier program faults in test {token} were not kept")
        for fault in faults.kept:
            into = fault.raw_ts - faults.started_ns / 1e9
            self.say(f"program_fault: {fault.named}, about {into:.1f} s into test {token}: {fault.message}")

    def moved_during(self, event: WorkerReported, world: World) -> tuple[WorkerReported, CoNotHeld | None]:
        slept = event.report.group is Group.SLEPT
        read = World(cpus_of=self.cpus_of, co_now=self.co_reads(), gap_grew=slept)
        co_moved = co_problem(self.state, self.co_at_worker_start, read)
        if slept and co_moved is None:
            return event, None
        stopped = self.state.session_id is None
        problem = co_moved or (None if stopped else setup_problem(self.state, world))
        if problem is not None:
            said = f"not judged: {problem[0].value}: {problem[1]}"
        elif self.shaper_off is not None:
            said = f"not judged: the Curve Shaper read {self.shaper_off} when the test was stopped, not its table"
        else:
            return event, None
        told = f"{said}; {event.report.detail}" if event.report.detail else said
        unjudged = replace(event, report=replace(event.report, group=Group.APPARATUS, detail=told))
        if co_moved is None:
            return unjudged, None
        reason, detail, cores = co_moved
        return unjudged, CoNotHeld(event.token, reason, detail, cores, event.report.evidence)

    def slept_through(self, event: WorkerReported) -> WorkerReported:
        slept = self.hardware.asleep_seconds() - self.asleep_at_worker_start
        if slept <= SLEEP_GAP_S or event.report.group is Group.SLEPT:
            return event
        said = f"the machine slept {slept:.0f} s during the test"
        detail = f"{said}; {event.report.detail}" if event.report.detail else said
        return replace(event, report=replace(event.report, group=Group.SLEPT, detail=detail))

    def at_rest(self) -> bool:
        s = self.state
        if s.lifecycle in (Lifecycle.COMPLETED, Lifecycle.ABORTED, Lifecycle.QUARANTINED, Lifecycle.IDLE):
            ended = self.worker is None or (not self.worker.thread.is_alive() and self.inbox.empty())
            return ended and self.timer is None
        unread = s.pause is not None and s.pause.cut is not None and self.worker is None and not self.inbox.empty()
        return s.lifecycle is Lifecycle.PAUSED and s.pause is not None and not unread

    def start(self, config: MachineConfig, session_id: int, seed: int, acknowledged: bool) -> None:
        world = self.world_for_start()
        self._note_reads(session_id, world.bios_co)
        self.post(Start(config, session_id, seed, acknowledged), world)

    def start_both(self, parent_id: int, session_id: int, seed: int) -> None:
        loaded, unread = self.store.load(parent_id)
        parent, boot = (None, None) if loaded is None else loaded[:2]
        found = None if parent is None else split_of(self.store.db, parent)
        world = replace(self.world_for_start(), stored=parent, stored_unread=unread, split=found)
        self._note_reads(session_id, world.bios_co)
        self.post(StartBoth(parent_id, session_id, seed), self._ended_in(parent_id, world, boot))

    def resume(self, session_id: int, reengage: bool = False, carry: bool = False, take_back: bool = False) -> None:
        child_id = self.store.new_session_id() if carry else None
        asked = Resume(session_id, reengage, child_id, take_back=take_back)
        self.post(asked, self.world_for_resume(session_id, self.world_checked()))

    def resume_for_abort(self, session_id: int, reengage: bool) -> bool:
        """Resume a stored session for an abort, which runs no test: only what reverting the CO needs is checked. A
        running or paused session the reader refuses, or whose last boot cannot be read, is ended aborted unread
        instead, and True says the abort went that way, refused or not."""
        reverting = replace(self.world(), preflight_refusal=self.hardware.revert_problem())
        world = self.world_for_resume(session_id, reverting)
        unread = world.stored_unread
        if unread is None or not any(
            s.id == session_id and s.status in HELD_STATUSES for s in self.store.db.list_machine_sessions()
        ):
            self.post(Resume(session_id, reengage, None, abort=True), world)
            return self.state.lifecycle is Lifecycle.ABORTED
        self._abort_unread(session_id, unread, reverting.preflight_refusal)
        return True

    def _abort_unread(self, session_id: int, unread: str, revert_problem: str | None) -> None:
        """End a held session the reader refuses as aborted without reading it: every core its CO journal shows it
        wrote in this boot goes to 0, then one transaction stores the status and the event that says why and what
        became of the CO, then the stock marker naming the session goes, as a stored abort's does."""
        if revert_problem is not None:
            self._refuse(revert_problem)
            return
        acting = SessionState(lifecycle=Lifecycle.ABORTED, session_id=session_id)
        cores, co = self._unread_co(session_id)
        failed = self._apply(acting, RevertAll(tuple((core, 0) for core in cores), True))
        if failed is not None:
            self._refuse(failed.error)
            return
        refused = ", ".join(str(core) for core in cores if self.resident[core] is None)
        if refused:
            co = (
                f"{co}; the write to cores {refused} was refused, so their CO is unknown: reboot or check the CO"
                " before tuning again"
            )
        text = f"aborted unread: {unread}; {co}"
        try:
            with self.store.db.transaction():
                self.store.db.abort_held_session(session_id)
                self.store.event(session_id, "aborted", text, self.boot)
        except HistoryError as exc:
            self._refuse(f"session {session_id} could not be marked aborted: {exc}")
            return
        self.say(f"aborted: {text}")
        failed = self._landed(session_id)
        if failed is not None:
            self._apply(acting, Announce("database_failed", failed.error))

    def _unread_co(self, session_id: int) -> tuple[tuple[int, ...], str]:
        """The cores an unread abort sends to stock, those its CO journal names in this boot unless another session
        wrote after it, and what its event says of the CO."""
        check = "so no CO was written: reboot or check the CO before tuning again"
        try:
            wrote = self.store.journal_rows(session_id, self.boot)
            taken = self.store.taken_over(session_id, self.boot)
        except HistoryError as exc:
            return (), f"its CO journal could not be read ({exc}), {check}"
        cores = tuple(sorted({row.core_id for row in wrote}))
        if not cores:
            return (), "nothing it wrote is resident in this boot"
        if taken:
            return (), f"another session wrote the CO after it in this boot, {check}"
        return cores, f"cores {', '.join(str(core) for core in cores)} sent to stock"

    def _refuse(self, refusal: str) -> None:
        self.refused = refusal
        self.say(f"refused: {refusal}")

    def continue_on_setup(self, acknowledged: bool) -> None:
        found = [(core, self.written_by_another(self.state, core)) for core, _ in self.state.baseline]
        outside = tuple((core, *theirs) for core, theirs in found if theirs is not None)
        world = replace(self.world_for_start(), outside=outside)
        self._note_reads(self.state.session_id, world.bios_co)
        self.post(ContinueOnSetup(self.store.new_session_id(), acknowledged), world)

    def restart_on_setup(self, acknowledged: bool) -> None:
        world = self.world_for_start()
        self._note_reads(self.state.session_id, world.bios_co)
        self.post(RestartOnSetup(self.store.new_session_id(), acknowledged), world)

    def validate(self, session_id: int, acknowledged: bool = False) -> None:
        checked = replace(self.world_checked(), bios_co=self.co_reads(), held_session=self.store.held_session())
        world = self.world_for_resume(session_id, checked)
        try:
            self._note_marked(session_id)
        except HistoryError as exc:
            self._refuse(f"session {session_id} is not validated, nothing was changed: {exc}")
            return
        self._note_reads(session_id, checked.bios_co)
        self.post(ValidateProfile(session_id, acknowledged), self._ended_in(session_id, world, self.stored_boot))

    def _ended_in(self, session_id: int, world: World, last: str | None) -> World:
        end = None if world.stored is None or last == self.boot else self.hardware.boot_end(last)
        if end is None or end.clean:
            return world
        held = may_hold(self.store.journal_rows(session_id, last))
        suspects = tuple(sorted(core for core, may in held.items() if unproven(may, session_id) is not None))
        return replace(world, stored_crash_suspects=suspects, stored_end_unread=end.problem)

    def run_until_rest(self, wait: float = 1.0) -> SessionState:
        with self.heartbeat.driven():
            while not self.at_rest():
                self.step(wait)
        return self.state


__all__ = ["Abort", "Close", "Hardware", "Identity", "LiveRig", "PauseRequest", "Runner", "Store"]

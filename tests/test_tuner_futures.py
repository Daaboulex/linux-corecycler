from __future__ import annotations

import ast
import contextlib
import copy
import ctypes
import fcntl
import functools
import gc
import math
import multiprocessing
import operator
import os
import pickle
import queue
import re
import signal
import sys
import tempfile
import time
import tomllib
import traceback
import tracemalloc
import typing
import zlib
from array import array
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from corecycler.engine.detector import ProgramFault, ProgramFaults
from corecycler.history.db import JournalRow
from corecycler.tuner import orders as orders_module
from corecycler.tuner.machine import session as session_module
from corecycler.tuner.machine.session import ALLCORE_LOADS, HELD, QUARANTINE_STREAK
from corecycler.tuner.machine.types import (
    HELD_STATUSES,
    ContinuationDue,
    ContinueOnSetup,
    Event,
    FailContext,
    InternalError,
    KernelLogRead,
    Lifecycle,
    Load,
    Mode,
    PauseReason,
    RestartOnSetup,
    SessionState,
    Stage,
    Start,
    StartBoth,
    ValidateProfile,
    Waiting,
    WorkerReported,
    World,
)
from corecycler.tuner.orders import Method, default_method, order_problem
from corecycler.tuner.wording import NO_SHAPER, table_words
from tests import _tuner_world
from tests._tuner_world import (
    LIES,
    SHAPER_SET,
    SHAPER_ZERO,
    Abort,
    Broken,
    Close,
    Evidence,
    Fake,
    Group,
    PauseRequest,
    Report,
    Resume,
    Stored,
    final_values,
    fresh,
    run_to_rest,
    start,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

PBO_AT = "ppt 200 tdc 160 edc 225 scalar 1 boost 200"
PBO_PARTS = ("ppt", "scalar")
SETUP_MOVES = ("app", "topology", *PBO_PARTS)
FAULTS = (
    "thermal",
    "apparatus",
    "slept",
    "false_fail",
    "evidence",
    "pause",
    "close",
    "crash",
    "refuse",
    "refuse_shaper",
    "dbfail",
    "read_fails",
    "hot",
    "abort",
    "unblamed",
    "mce_other",
    "crash_mce",
    "crash_shared",
    "crash_writing",
    "crash_stored",
    "killed_stored",
    "mce_late",
    "validate",
    "validate_told",
    "profile",
    "setup",
    "kernel",
    "continue",
    "restart",
    "outside",
    "reengage",
    "program_fault",
    "paused_hot",
    "start",
    "named_unowned",
    "skipped",
    "crash_mce_between",
    "runner_raised",
    "kernel_unreadable",
    "kernel_mce",
    "ccd_map_unknown",
    "co_range_unknown",
    "tjmax_read",
    "stays_hot",
    "crash_mce_unowned",
    "crash_mce_away",
    "crash_committed",
    "kernel_mce_unowned",
    "mce_logged",
    "mce_theirs",
    "kernel_mce_theirs",
    "slow_stop",
    "linger_raise",
    "bios_co",
    "sleep",
    "shaper",
    "bios_co_tuned",
    "fact_unread",
    "both",
    "killed",
    "suspect",
    *SETUP_MOVES,
)
BETWEEN_RUNS = ("ccd_map_unknown", "co_range_unknown", "tjmax_read")
CRASHES_IN_A_TEST = ("crash_mce", "crash_shared", "crash_stored", "killed_stored", "crash_committed")
FOREIGN_FAULTS = ProgramFaults(
    100_000_000_000,
    (
        ProgramFault(
            "wireplumber",
            2884,
            23,
            7,
            "wireplumber[2884]: segfault at 0 ip 00007f6d4a3c2e17 sp 00007ffd2b8e6f40 error 4 in "
            "libasound.so.2.0.0[5ae17,7f6d4a368000+b6000] likely on CPU 23 (core 7, socket 0)",
            115.5,
        ),
    ),
    0,
)


def next_id(fake: Fake) -> int:
    return max(fake.state.session_id or 0, fake.db.session_id if fake.db is not None else 0) + 1


def held_id(fake: Fake) -> int:
    return fake.db.session_id if fake.db is not None else fake.state.session_id or 1


def started(fake: Fake, acknowledged: bool = True, **changes) -> Start:
    method = default_method(fake.config.selected, dict(fake.layout.domain_of))
    return Start(replace(fake.config, **{"method": method, **changes}), next_id(fake), 7, acknowledged=acknowledged)


def first_selected(fake: Fake) -> int:
    return fake.config.selected[0]


PRESSES: dict[str, typing.Callable[[Fake], object]] = {
    "start": lambda fake: started(fake),
    "start_unacknowledged": lambda fake: started(fake, acknowledged=False),
    "start_knob_below_floor": lambda fake: started(fake, coarse_step=0),
    "start_knob_endless": lambda fake: started(fake, cool_min_s=math.inf),
    "start_fine_above_coarse": lambda fake: started(fake, fine_step=fake.config.coarse_step + 1),
    "start_offset_outside_the_cpu": lambda fake: started(fake, max_offset=-1000),
    "start_core_started_twice": lambda fake: started(
        fake, starts=((first_selected(fake), -1), (first_selected(fake), -1))
    ),
    "start_outside_the_offset": lambda fake: started(
        fake, starts=((first_selected(fake), fake.config.max_offset - 1),)
    ),
    "start_cooling_inverted": lambda fake: started(fake, cool_min_s=fake.config.cool_cap_s + 1),
    "start_stage_seconds_missing": lambda fake: started(fake, stage_seconds=()),
    "start_no_cores": lambda fake: started(fake, selected=(), starts=()),
    "start_core_selected_twice": lambda fake: started(fake, selected=(first_selected(fake), first_selected(fake))),
    "start_unmapped_core": lambda fake: started(fake, selected=(*fake.config.selected, 99), method=Method.SEQUENTIAL),
    "start_alternate": lambda fake: started(fake, method=Method.ALTERNATE),
    "start_shaper": lambda fake: started(fake, mode=Mode.SHAPER),
    "start_both_mode": lambda fake: started(fake, mode=Mode.BOTH),
    "resume": lambda fake: Resume(held_id(fake), child_id=next_id(fake)),
    "resume_to_abort": lambda fake: Resume(held_id(fake), abort=True),
    "resume_another": lambda fake: Resume(held_id(fake) + 1, child_id=next_id(fake) + 1),
    "resume_superseded": lambda fake: Resume(max(fake.superseded, default=held_id(fake) + 1), child_id=next_id(fake)),
    "reengage": lambda fake: Resume(held_id(fake), reengage=True, child_id=next_id(fake)),
    "validate": lambda fake: ValidateProfile(held_id(fake)),
    "continue": lambda fake: ContinueOnSetup(next_id(fake)),
    "continue_acknowledged": lambda fake: ContinueOnSetup(next_id(fake), acknowledged=True),
    "restart": lambda fake: RestartOnSetup(next_id(fake), acknowledged=True),
    "restart_unacknowledged": lambda fake: RestartOnSetup(next_id(fake)),
    "pause": lambda fake: PauseRequest(),
    "abort": lambda fake: Abort(),
    "close": lambda fake: Close(),
}
SIGNALS = frozenset({"pause", "abort", "close"})
CONTINUES = frozenset({"continue", "continue_acknowledged"})
AFTER_A_RESUME = CONTINUES | {"restart", "restart_unacknowledged"}
BETWEEN_TWO_READS = ("profile", "lie", "fact_unread")
LATE: dict[str, typing.Callable[[Fake], object]] = {
    "report": lambda fake: WorkerReported(-1, Report(Group.PASS, 1.0)),
    "timer": lambda fake: ContinuationDue(-1),
    "kernel_log": lambda fake: KernelLogRead(-1),
    "runner_error": lambda fake: InternalError("the test runner raised RuntimeError('late')"),
}
TOLD = {"lie": LIES, "press": PRESSES, "late": LATE}
BUDGETED = frozenset({*FAULTS, *TOLD, "resume", "total"})


def clone(fake: Fake) -> Fake:
    twin = copy.copy(fake)
    for name, value in vars(fake).items():
        if type(value).__hash__ is None:
            setattr(twin, name, copy.copy(value))
    twin.log = []
    return twin


KEY_LEAVES_OUT = {
    "log": "the lines one move printed, read after that move and emptied on every clone",
    "journal_seq": "the number the next journal row takes, above every row's: the world reads row numbers only "
    "against each other, so the key holds the rows renumbered by rank",
    "handling": "the event the world is handling, set by every event before its one read",
}


def renumbered(rows: tuple[JournalRow, ...]) -> tuple[JournalRow, ...]:
    rank = {number: index for index, number in enumerate(sorted(row.id for row in rows))}
    return tuple(replace(row, id=rank[row.id]) for row in rows)


@functools.cache
def field_names(kind: type) -> tuple[str, ...]:
    return tuple(f.name for f in fields(kind))


NUMBERS: dict = {}


def numbered(value: object) -> int:
    """The number of a value, one for all equal values. A container is numbered by its kind and the numbers of what it
    holds, so it never equals a value that holds such numbers itself."""
    kind = type(value)
    if kind.__hash__ is None:
        if isinstance(value, dict):
            value = (kind, frozenset((k, numbered(v)) for k, v in value.items()))
        elif isinstance(value, set):
            value = (kind, frozenset(map(numbered, value)))
        elif isinstance(value, list):
            value = (kind, *map(numbered, value))
        else:
            value = (kind, *(numbered(getattr(value, name)) for name in field_names(kind)))
    return NUMBERS.setdefault(value, len(NUMBERS))


KEYED = (
    *(name for name in field_names(Fake) if name not in {*KEY_LEAVES_OUT, "state"}),
    *(f"state.{name}" for name in field_names(SessionState)),
)
JOURNALS = ("journal", "dead_journal")
VALUES = operator.attrgetter(*KEYED)


class Read(typing.NamedTuple):
    values: tuple
    numbers: tuple[int, ...]


def read(fake: Fake, before: Read | None = None) -> Read:
    """Every field of a world with its number. A field equal to the one of the world it was cloned from keeps that
    number, which is the same one and spares most of the work."""
    values = VALUES(fake)
    olds, numbers = (values, (None,) * len(values)) if before is None else before
    return Read(
        values,
        tuple(
            number
            if number is not None and (value is old or value == old)
            else numbered(list(renumbered(value)) if name in JOURNALS else value)
            for name, value, old, number in zip(KEYED, values, olds, numbers, strict=True)
        ),
    )


USER_RESUMES = 3


def interrupted(fake: Fake) -> bool:
    return (
        fake.boot_resume_due
        and fake.state.lifecycle is Lifecycle.IDLE
        and fake.db is not None
        and fake.db.status == "running"
    )


def ended(fake: Fake) -> bool:
    s = fake.state
    if s.lifecycle in (Lifecycle.COMPLETED, Lifecycle.ABORTED, Lifecycle.QUARANTINED, Lifecycle.IDLE):
        return fake.worker is None and fake.lingering is None and fake.timer is None
    return s.lifecycle is Lifecycle.PAUSED


def resumable(fake: Fake) -> bool:
    return ended(fake) and fake.db is not None and fake.db.status in ("running", "paused", "aborted")


def false_failure(spec) -> Report:
    context = FailContext(True, tuple(dict(spec.vector)), False) if spec.load is Load.HOT else None
    return Report(Group.SILICON, spec.seconds, context=context)


def foreign_core(fake: Fake) -> int | None:
    owned = {core for core, _ in fake.state.baseline}
    return next((core for core, _ in fake.layout.cpus_of if core not in owned), None)


def unheld(fake: Fake) -> int | None:
    if fake.db is None:
        return None
    owned = {core for core, _ in fake.db.baseline}
    return next((core for core, _ in fake.layout.cpus_of if core not in owned), None)


def last_written(fake: Fake, core: int) -> int | None:
    return next((row.value for row in reversed(fake.journal) if row.core_id == core and row.confirmed), None)


def last_survived(fake: Fake) -> int:
    """The value the first tuned core last came through a test at, 0 when there is none."""
    return next(iter(fake.proven.get(fake.db.baseline[0][0], ())), 0)


def cooling(fake: Fake) -> bool:
    slot = fake.state.slot
    return isinstance(slot, Waiting) and slot.cool_below_c is not None


def run_alone(fake: Fake, event: object) -> str | None:
    fake.new_process()
    return fake.post(event)


def user_resume(fake: Fake) -> Resume:
    """The user's resume: plain, and taking back once the session has paused over a core another program wrote."""
    pause = fake.state.pause
    left = pause is not None and pause.reason is PauseReason.OUTSIDE_WRITE
    return Resume(held_id(fake), child_id=next_id(fake), take_back=left)


def resumed_then(fake: Fake, then: str) -> None:
    fake.new_process()
    if fake.post(Resume(held_id(fake), child_id=next_id(fake) if then in CONTINUES else None)) is None:
        fake.then = then


def abort_held(fake: Fake) -> None:
    fake.new_process()
    if "World.stored_unread" in fake.lies and fake.db is not None and fake.db.status in HELD_STATUSES:
        fake.lies = ()
        fake.abort_unread()
        return
    if fake.post(PRESSES["resume_to_abort"](fake)) is None and fake.state.lifecycle is not Lifecycle.ABORTED:
        fake.post(Abort())


def moves(fake: Fake, budget: dict[str, int]) -> list[tuple[str, dict[str, int]]]:
    out: list[tuple[str, dict[str, int]]] = []
    s = fake.state
    if fake.then is not None and ended(fake):
        out.append(("then", budget))
        for family in BETWEEN_TWO_READS:
            if budget.get(family, 0) > 0 and budget["total"] > 0:
                spent = {**budget, family: budget[family] - 1, "total": budget["total"] - 1}
                out.extend([(family, spent)] if family in FAULTS else [(f"{family}:{name}", spent) for name in LIES])
        return out
    if not ended(fake):
        if fake.worker is not None:
            out.append(("deliver", budget))
        elif fake.timer is not None:
            out.append(("fire", budget))
        elif fake.lingering is not None:
            out.append(("linger_report", budget))
    elif interrupted(fake):
        out.append(("resume", budget))
    elif resumable(fake) and budget.get("resume", USER_RESUMES) > 0:
        out.append(("resume", {**budget, "resume": budget.get("resume", USER_RESUMES) - 1}))
    for fault in FAULTS:
        if budget.get(fault, 0) <= 0 or budget["total"] <= 0:
            continue
        spent = {**budget, fault: budget[fault] - 1, "total": budget["total"] - 1}
        if fault in (
            "thermal",
            "apparatus",
            "slept",
            "false_fail",
            "evidence",
            "unblamed",
            "mce_other",
            "program_fault",
            "suspect",
        ) and (fake.worker is None):
            continue
        if fault == "pause" and ended(fake):
            continue
        if fault == "close" and ended(fake) and s.lifecycle not in HELD:
            continue
        if fault == "abort" and ended(fake) and (fake.db is None or fake.db.status not in HELD_STATUSES):
            continue
        if fault in CRASHES_IN_A_TEST and fake.worker is None:
            continue
        if fault == "crash_mce_unowned" and (fake.worker is None or foreign_core(fake) is None):
            continue
        if fault == "crash_mce_away" and not fake.read_away():
            continue
        if fault == "kernel_mce_unowned" and not (
            fake.worker is None
            and fake.timer is not None
            and fake.state.session_id in fake.unread
            and foreign_core(fake) is not None
        ):
            continue
        if fault == "mce_logged" and not (ended(fake) and fake.db is not None and fake.db.status in HELD_STATUSES):
            continue
        if fault == "mce_theirs" and not any(value for _, value in fake.read_away()):
            continue
        if fault == "slow_stop" and fake.worker is None:
            continue
        if fault == "linger_raise" and (fake.lingering is None or ended(fake)):
            continue
        if fault == "bios_co" and not (ended(fake) and unheld(fake) is not None):
            continue
        if fault == "bios_co_tuned" and not (ended(fake) and fake.db is not None):
            continue
        if fault == "fact_unread" and dict(fake.setup)["bios"] == BIOS_UNREAD:
            continue
        if fault == "mce_late" and not (
            ended(fake) and fake.db is not None and fake.db.status in HELD_STATUSES and last_survived(fake)
        ):
            continue
        if fault in ("sleep", "crash_writing") and not (
            s.lifecycle is Lifecycle.RUNNING and fake.worker is None and fake.timer is not None
        ):
            continue
        if fault == "runner_raised" and fake.worker is None:
            continue
        if fault in ("kernel_unreadable", "kernel_mce", "kernel_mce_theirs") and not (
            fake.worker is None and fake.timer is not None and fake.state.session_id in fake.unread
        ):
            continue
        if fault == "paused_hot" and (fake.worker is None or fake.worker.spec.load is not Load.HOT):
            continue
        if fault == "named_unowned" and (fake.worker is None or fake.worker.spec.load not in ALLCORE_LOADS):
            continue
        if fault == "skipped" and (fake.worker is None or fake.worker.spec.load is not Load.MEMORY):
            continue
        if fault == "crash_mce_between" and (fake.worker is not None or s.lifecycle is not Lifecycle.RUNNING):
            continue
        completed = ended(fake) and fake.db is not None and fake.db.status == "completed"
        if fault in ("validate", "validate_told") and not completed:
            continue
        if fault == "validate_told" and not fake.outside:
            continue
        if fault == "start" and (not ended(fake) or fake.db is None or fake.db.status in HELD_STATUSES):
            continue
        if fault == "both" and not (ended(fake) and fake.db is not None):
            continue
        if fault == "killed" and s.lifecycle not in (Lifecycle.RUNNING, Lifecycle.PAUSING):
            continue
        if fault == "crash" and s.lifecycle is Lifecycle.IDLE:
            continue
        if fault in ("refuse", "hot") and s.lifecycle is not Lifecycle.RUNNING:
            continue
        if fault == "refuse_shaper" and not (ended(fake) and fake.db is not None and fake.db.shaper):
            continue
        if fault == "read_fails" and not (interrupted(fake) or resumable(fake)):
            continue
        if fault == "dbfail" and not (s.lifecycle is Lifecycle.RUNNING or ended(fake)):
            continue
        if fault in ("setup", "kernel", *SETUP_MOVES) and not ended(fake):
            continue
        if fault in BETWEEN_RUNS and not ended(fake):
            continue
        if fault == "outside" and not (
            s.lifecycle is Lifecycle.RUNNING
            or (completed and budget.get("validate_told", 0) > 0 and not fake.outside)
            or (s.lifecycle is Lifecycle.PAUSED and budget.get("resume", USER_RESUMES) > 0)
        ):
            continue
        if fault == "stays_hot" and not (fake.timer is not None and cooling(fake)):
            continue
        if fault == "reengage" and not (ended(fake) and fake.db is not None and fake.db.status == "quarantined"):
            continue
        if fault in ("continue", "restart") and not (
            ended(fake) and fake.db is not None and fake.db.status == "paused" and fake.db.setup != fake.reads()
        ):
            continue
        out.append((fault, spent))
    for family, table in TOLD.items():
        if budget.get(family, 0) <= 0 or budget["total"] <= 0:
            continue
        spent = {**budget, family: budget[family] - 1, "total": budget["total"] - 1}
        out.extend(
            (f"{family}:{name}", spent)
            for name in table
            if family == "lie" or (family == "press" and name not in SIGNALS) == ended(fake)
        )
    return out


def moved_fact(setup: tuple[tuple[str, str], ...], move: str) -> tuple[tuple[str, str], ...]:
    facts = dict(setup)
    if move in PBO_PARTS:
        words = facts["pbo"].split()
        parts = dict(zip(words[::2], words[1::2], strict=True))
        facts["pbo"] = " ".join(f"{name} {int(value) + (name == move)}" for name, value in parts.items())
    else:
        facts[move] = str(int(facts.get(move, "0")) + 1)
    return tuple(sorted(facts.items()))


def act(fake: Fake, move: str) -> None:
    family, _, name = move.partition(":")
    if family == "lie":
        fake.lies = (*fake.lies, name)
        return
    if family == "press" and name in AFTER_A_RESUME:
        resumed_then(fake, name)
        return
    if family == "press" and name == "resume_to_abort":
        abort_held(fake)
        return
    if family == "press" and name not in SIGNALS:
        run_alone(fake, PRESSES[name](fake))
        return
    if family in TOLD:
        fake.post(TOLD[family][name](fake))
        return
    worker_spec = fake.worker.spec if fake.worker is not None else None
    match move:
        case "deliver":
            fake.deliver()
        case "fire":
            fake.fire()
            if fake.cools and fake.temperature is not None and fake.temperature > 90 and fake.timer is not None:
                fake.temperature = 60.0
        case "then":
            then, fake.then = fake.then, None
            s = fake.state
            if s.lifecycle is Lifecycle.PAUSED and s.pause is not None and s.pause.reason is PauseReason.SETUP_CHANGED:
                fake.post(PRESSES[then](fake))
        case "resume":
            fake.boot_resume_due = False
            run_alone(fake, user_resume(fake))
        case "thermal":
            fake.temperature = 99.0
            fake.deliver(Report(Group.THERMAL, 5.0))
        case "apparatus":
            fake.deliver(Report(Group.APPARATUS, 1.0, detail="injected"))
        case "slept":
            fake.slept = True
            fake.deliver(Report(Group.SLEPT, 1.0))
        case "false_fail":
            fake.deliver(false_failure(worker_spec))
        case "evidence":
            others = [c for c in fake.edges if c != worker_spec.core]
            target = others[0] if others else worker_spec.core
            fake.deliver(Report(Group.PASS, worker_spec.seconds, evidence=(Evidence(target, True),) * 2))
        case "validate":
            run_alone(fake, ValidateProfile(fake.db.session_id))
        case "validate_told":
            run_alone(fake, ValidateProfile(fake.db.session_id, acknowledged=True))
        case "start":
            fake.new_process()
            start(fake, session_id=fake.db.session_id + 1)
        case "both":
            run_alone(fake, StartBoth(fake.db.session_id, next_id(fake), 7))
        case "killed":
            fake.new_process()
            fake.boot_resume_due = True
        case "profile":
            fake.power = (("platform profile", "power-saver" if fake.power == BALANCED else "balanced"),)
        case "setup":
            fake.reboot()
            now = dict(fake.setup)
            fake.setup = tuple(sorted({**now, "bios": "B" if now["bios"] == "A" else "A"}.items()))
        case "app" | "topology" | "ppt" | "scalar":
            fake.setup = moved_fact(fake.setup, move)
        case "shaper":
            shaper = SHAPER_SET if fake.shaper_now() == SHAPER_ZERO else SHAPER_ZERO
            fake.setup = tuple(sorted({**dict(fake.setup), "curve_shaper": shaper}.items()))
            fake.shaper_written, fake.shaper_outside = None, True
        case "kernel":
            fake.reboot()
            now = dict(fake.setup)
            fake.setup = tuple(sorted({**now, "kernel": f"K{int(now.get('kernel', 'K0')[1:]) + 1}"}.items()))
            fake.edges_hot = fake.edges_hot or fake.edges
            fake.edges_transient = fake.edges_transient or fake.edges
            fake.edges_memory = fake.edges_memory or fake.edges
            deepest = min(fake.edges, key=fake.edges.__getitem__)
            fake.edges = {**fake.edges, deepest: min(0, fake.edges[deepest] + 1)}
        case "outside":
            core = (fake.state.baseline or fake.db.baseline)[0][0]
            fake.co[core] = fake.config.max_offset - 1
            fake.outside.add(core)
        case "continue" | "restart":
            resumed_then(fake, move)
        case "reengage":
            run_alone(fake, PRESSES["reengage"](fake))
        case "pause":
            fake.post(PauseRequest())
        case "abort" if ended(fake):
            abort_held(fake)
        case "abort":
            fake.post(Abort())
        case "close":
            fake.post(Close())
        case "crash":
            fake.crash()
        case "refuse":
            fake.faults.refuse_writes = 1
        case "refuse_shaper":
            fake.faults.refuse_tables = 1
        case "read_fails":
            fake.faults.fail_reads = 1
        case "dbfail":
            fake.faults.fail_commits = 1
        case "hot":
            fake.temperature = 99.0
        case "stays_hot":
            fake.temperature = 99.0
            fake.cools = False
        case "unblamed":
            fake.deliver(Report(Group.ENVIRONMENT, 1.0, unblamed_corrected=True))
        case "suspect":
            fake.deliver(Report(Group.SUSPECT, worker_spec.seconds, detail="injected", suspect="aborted"))
        case "mce_other":
            others = [c for c in fake.edges if c != worker_spec.core]
            target = others[0] if others else worker_spec.core
            fake.deliver(Report(Group.PASS, worker_spec.seconds, evidence=(Evidence(target, False),)))
        case "crash_mce":
            fake.crash(evidence=(Evidence(worker_spec.core, False),))
        case "crash_shared":
            fake.crash(shared=True)
        case "crash_writing":
            fake.crash_while_writing()
        case "crash_stored":
            others = [c for c in fake.edges if c != worker_spec.core]
            fake.result_unstored(false_failure(worker_spec))
            fake.crash(evidence=tuple(Evidence(core, False) for core in others[:1]))
        case "killed_stored":
            fake.result_unstored()
            fake.new_process()
            fake.boot_resume_due = True
        case "mce_late":
            record = Evidence(fake.db.baseline[0][0], True, last_survived(fake))
            fake.logged = (*fake.logged, (fake.boot, record))
        case "program_fault":
            fake.deliver(replace(fake.verdict_for(worker_spec), program_faults=FOREIGN_FAULTS))
        case "paused_hot":
            context = FailContext(False, tuple(dict(worker_spec.vector)), True)
            fake.deliver(Report(Group.SILICON, worker_spec.seconds, context=context))
        case "named_unowned":
            unowned = next(core for core, _ in fake.layout.cpus_of if core not in dict(worker_spec.vector))
            fake.deliver(Report(Group.SILICON, worker_spec.seconds, named=(unowned,)))
        case "skipped":
            fake.deliver(Report(Group.PASS, 0.0, skipped="injected"))
        case "ccd_map_unknown":
            fake.layout = replace(fake.layout, domain_of=tuple((core, None) for core, _ in fake.layout.domain_of))
            fake.setup = tuple(sorted({**dict(fake.setup), "ccd map": "unknown"}.items()))
        case "co_range_unknown":
            fake.co_range = None
        case "tjmax_read":
            fake.tjmax_c = 89.0
        case "runner_raised":
            fake.raise_in_runner()
        case "kernel_unreadable":
            fake.fire(problem="injected")
        case "kernel_mce":
            fake.fire(evidence=(Evidence(fake.layout.cpus_of[0][0], False),))
        case "crash_mce_between":
            fake.crash(evidence=tuple(Evidence(core, False) for core, _ in fake.state.baseline))
        case "crash_mce_unowned":
            fake.crash(evidence=(Evidence(foreign_core(fake), False),), blamed=False)
        case "crash_mce_away":
            fake.crash(evidence=tuple(Evidence(core, False) for core, _ in fake.read_away()))
        case "crash_committed":
            fake.stored_then_died()
            fake.crash(evidence=(Evidence(worker_spec.core, False),))
        case "kernel_mce_unowned":
            fake.fire(evidence=(Evidence(foreign_core(fake), False),))
        case "mce_logged":
            core = fake.db.baseline[0][0]
            fake.logged = (*fake.logged, (fake.boot, Evidence(core, False, last_written(fake, core))))
        case "mce_theirs":
            core, value = next(read for read in fake.read_away() if read[1])
            fake.logged_theirs = (*fake.logged_theirs, (fake.boot, Evidence(core, False, value)))
        case "kernel_mce_theirs":
            fake.fire(theirs=(Evidence(fake.layout.cpus_of[0][0], True, -1),))
        case "bios_co":
            core = unheld(fake)
            fake.reboot()
            fake.bios = {**fake.bios, core: fake.bios[core] - 1}
            fake.co = dict(fake.bios)
        case "bios_co_tuned":
            core = fake.db.baseline[0][0]
            fake.reboot()
            fake.bios = {**fake.bios, core: fake.bios[core] - 1}
            fake.co = dict(fake.bios)
        case "fact_unread":
            fake.setup = tuple(sorted({**dict(fake.setup), "bios": BIOS_UNREAD}.items()))
        case "sleep":
            fake.co = dict(fake.bios)
            fake.outside = set()
            fake.slept = True
        case "slow_stop":
            fake.faults.slow_stops = 1
        case "linger_report":
            fake.linger_report()
        case "linger_raise":
            fake.lingering = None
            fake.post(InternalError("the test runner raised RuntimeError('late')"))
        case _:
            raise AssertionError(move)


@dataclass
class Survey:
    states: int = 0
    leaves: dict[str, int] = field(default_factory=dict)
    taken: dict[str, int] = field(default_factory=dict)
    by_itself: int = 0
    bisected: set[Stage] = field(default_factory=set)
    quick_crashes: int = 0
    tightened_after_one_off: set[Stage] = field(default_factory=set)
    crashed: set[int] = field(default_factory=set)
    reached: set[str] = field(default_factory=set)
    own_steps: int = 0
    longest_own_run: int = 0

    def add(self, other: Survey) -> None:
        for f in fields(self):
            mine, theirs = getattr(self, f.name), getattr(other, f.name)
            if isinstance(mine, int):
                setattr(self, f.name, mine + theirs)
            elif isinstance(mine, dict):
                for name, count in theirs.items():
                    mine[name] = mine.get(name, 0) + count
            else:
                mine |= theirs


MACHINE_MOVES = frozenset({"deliver", "fire", "linger_report"})


def validation_reach(node: Fake, move: str) -> str | None:
    flow = node.state.flow
    if flow is None or flow.validating is None:
        return None
    live = flow.live1
    if move == "crash" and node.worker is None and live is not None and flow.stage is Stage.LIVE1:
        done = live.index >= len(node.state.cores) and not live.requeue and live.solo is None
        return "a dead boot after the last LIVE1 test" if done else None
    if move == "skipped" and Stage.MEMORY in node.owed:
        return "a skipped MEMORY test it owes"
    if move == "mce_other":
        spec = node.worker.spec
        target = next((core for core in node.edges if core != spec.core), spec.core)
        return "a machine check at a stock core" if dict(spec.vector).get(target) == 0 else None
    return None


BETWEEN_SLOTS = "a dead boot between two slots of a bisection, every owned core at its baseline"


def state_key(world: Read, budget: int) -> bytes:
    return array("I", (*world.numbers, budget)).tobytes()


def place(fake: Fake) -> str:
    s = fake.state
    words = [s.lifecycle.value]
    if s.flow is not None:
        words.append(s.flow.stage.value)
    if s.pause is not None:
        words.append(s.pause.reason.value)
    return sys.intern(" ".join(words))


LONGEST_RUN = 2000


def ran_too_long(run: int, trail: tuple[str, ...]) -> Broken:
    return Broken(f"the machine ran {run} steps by itself without coming to rest: {trail[-12:]}")


class OwnSteps:
    """Every step the machine took by itself, from a state's number to the next one's. A state offers at most one."""

    def __init__(self) -> None:
        self.sources, self.targets, self.words = array("q"), array("q"), array("H")
        self.said: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self.sources)

    def add(self, source: int, target: int, words: str) -> None:
        self.sources.append(source)
        self.targets.append(target)
        self.words.append(self.said.setdefault(words, len(self.said)))

    def extend(self, other: OwnSteps) -> None:
        said = [self.said.setdefault(words, len(self.said)) for words in other.said]
        self.sources.extend(other.sources)
        self.targets.extend(other.targets)
        self.words.extend(array("H", (said[code] for code in other.words)))


NO_STEP, UNREAD, ON_THE_TRAIL = -1, -1, -2


def judge_own_steps(steps: OwnSteps) -> int:
    size = max((*steps.sources, *steps.targets), default=-1) + 1
    after, words = array("q", [NO_STEP]) * size, array("H", [0]) * size
    for source, target, code in zip(steps.sources, steps.targets, steps.words, strict=True):
        if after[source] != NO_STEP:
            raise ValueError(f"state {source} takes two steps of its own")
        after[source], words[source] = target, code
    run = array("q", [UNREAD]) * size
    for root in range(size):
        trail, at = [], root
        while at != NO_STEP and run[at] == UNREAD:
            run[at] = ON_THE_TRAIL
            trail.append(at)
            at = after[at]
        if at != NO_STEP and run[at] == ON_THE_TRAIL:
            said = list(steps.said)
            loop = [said[words[state]] for state in trail[trail.index(at) :]]
            raise Broken(f"a loop of the machine's own steps never comes to rest: {' -> '.join(loop)}")
        length = -1 if at == NO_STEP else run[at]
        for state in reversed(trail):
            length += 1
            run[state] = length
    longest = max(run, default=0)
    if longest > LONGEST_RUN:
        raise ran_too_long(longest, ())
    return longest


def too_many(cap: int) -> Broken:
    return Broken(f"more than {cap} reachable states: the machine may not be bounded")


def known(budget: dict[str, int]) -> dict[str, int]:
    unknown = sorted(set(budget) - BUDGETED)
    if unknown:
        raise ValueError(f"the budget names {', '.join(unknown)}: the walk knows no such move")
    return budget


def owner(fake: Fake, left: dict[str, int], processes: int) -> int:
    """The process that walks a state. It is read from what the machine's own steps seldom change, so a run of them
    mostly stays in one process and few states are packed and sent."""
    s = fake.state
    seen_from = (
        int(fake.now // OWNED_FOR_S),
        s.lifecycle.value,
        s.session_id,
        s.flow and s.flow.stage.value,
        fake.boot,
        sorted(left.items()),
    )
    return zlib.crc32(repr(seen_from).encode()) % processes


OWNED_FOR_S = 20.0


class Share:
    """The states of a walk one process owns, each walked once, and the children it hands to their owners."""

    def __init__(self, index: int, processes: int) -> None:
        self.index, self.processes = index, processes
        self.survey, self.steps = Survey(), OwnSteps()
        self.numbers: dict[bytes, int] = {}
        self.left: tuple[dict[str, int] | None, int] = (None, 0)
        self.stack: list[tuple] = []
        self.sending: dict[int, list[tuple]] = {}

    def step(self) -> None:
        node, left, path, before, run, world = self.stack.pop()
        world = read(node) if world is None else world
        if left is not self.left[0]:
            self.left = (left, numbered(left))
        k = state_key(world, self.left[1])
        number = self.numbers.get(k)
        if number is None:
            number = self.numbers[k] = len(self.numbers) * self.processes + self.index
            where = place(node)
            for child, after, trail, its in expand(self.survey, node, left, path, world):
                own = trail[-1] in MACHINE_MOVES
                if own and run >= LONGEST_RUN:
                    raise ran_too_long(run + 1, trail)
                came = (number, f"{where} {trail[-1]}") if own else None
                to = self.index if self.processes == 1 else owner(child, after, self.processes)
                if to == self.index:
                    self.stack.append((child, after, trail, came, run + 1 if own else 0, its))
                else:
                    self.sending.setdefault(to, []).append((child, after, trail, came, run + 1 if own else 0, None))
        if before is not None:
            self.steps.add(before[0], number, before[1])


def explore_in_one_process(fake: Fake, budget: dict[str, int], cap: int) -> Survey:
    known(budget)
    NUMBERS.clear()
    try:
        share = Share(0, 1)
        share.stack.append((fake, budget, (), None, 0, None))
        while share.stack:
            share.step()
            if share.survey.states > cap:
                raise too_many(cap)
        return judged(share.survey, share.steps)
    finally:
        NUMBERS.clear()


def judged(survey: Survey, steps: OwnSteps) -> Survey:
    survey.own_steps = len(steps)
    survey.longest_own_run = judge_own_steps(steps)
    return survey


PROCESSES_PER_WALK = int(os.environ.get("TUNER_WALK_PROCESSES", "8"))
GRACE_S = 5.0
PR_SET_PDEATHSIG = 1


def explore(fake: Fake, budget: dict[str, int], cap: int) -> Survey:
    if PROCESSES_PER_WALK < 1:
        raise ValueError(f"TUNER_WALK_PROCESSES is {PROCESSES_PER_WALK}: a walk needs at least one process")
    cores = len(os.sched_getaffinity(0))
    processes = min(cores, PROCESSES_PER_WALK)
    with walk_slot(cores // processes) as held:
        if held:
            return explore_on_cores(fake, budget, cap, processes)
    return explore_in_one_process(fake, budget, cap)


@contextlib.contextmanager
def walk_slot(slots: int) -> Iterator[bool]:
    folder = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    handles = [(folder / f"corecycler-walk-{index}.lock").open("a") for index in range(slots)]
    try:
        yield any(took(handle) for handle in handles)
    finally:
        for handle in handles:
            handle.close()


def took(handle: typing.IO[str]) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def explore_on_cores(fake: Fake, budget: dict[str, int], cap: int, processes: int) -> Survey:
    known(budget)
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([__name__])
    inboxes = [context.Queue() for _ in range(processes)]
    results = context.Queue()
    in_flight_and_walked = context.Array("q", [1, 0])
    stop = context.Event()
    inboxes[owner(fake, budget, processes)].put(packed([(fake, budget, (), None, 0, None)]))
    walkers = [
        context.Process(target=walk_share, args=(index, inboxes, results, in_flight_and_walked, stop, cap), daemon=True)
        for index in range(processes)
    ]
    survey, steps = Survey(), OwnSteps()
    failures: list[tuple[str, bool]] = []
    try:
        for walker in walkers:
            walker.start()
        waiting = set(range(processes))

        def receive(item: tuple) -> None:
            index, share, taken_alone, failure, broken = item
            waiting.discard(index)
            if failure is not None:
                failures.append((failure, broken))
                return
            survey.add(share)
            steps.extend(taken_alone)

        while waiting and not failures:
            try:
                receive(results.get(timeout=1.0))
            except queue.Empty:
                ended = [index for index in sorted(waiting) if walkers[index].exitcode is not None]
                while True:
                    try:
                        receive(results.get_nowait())
                    except queue.Empty:
                        break
                for index in ended:
                    if index in waiting:
                        code = walkers[index].exitcode
                        failures.append((f"walk process {index} ended with code {code} before it reported", False))
                        waiting.discard(index)
                        stop.set()
    finally:
        stop.set()
        for walker in walkers:
            if walker.pid is not None:
                walker.join(GRACE_S)
                if walker.is_alive():
                    walker.kill()
                    walker.join()
    if failures:
        failure, broken = failures[0]
        raise Broken(failure) if broken else RuntimeError(failure)
    return judged(survey, steps)


TAKEN_AT_ONCE = 4096
WALKED_AT_ONCE = 64
SWITCH_S = 0.0001
LOWEST_PRIORITY = 19


def packed(items: list) -> bytes:
    return pickle.dumps(items, protocol=pickle.HIGHEST_PROTOCOL)


def taken(inbox) -> list | None:
    try:
        items = pickle.loads(inbox.get(timeout=0.05))
    except queue.Empty:
        return None
    while len(items) < TAKEN_AT_ONCE:
        try:
            items += pickle.loads(inbox.get_nowait())
        except queue.Empty:
            break
    return items


def walk_share(index: int, inboxes: list, results, in_flight_and_walked, stop, cap: int) -> None:
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
    if os.getppid() == 1:
        return
    os.nice(LOWEST_PRIORITY - os.nice(0))
    sys.setswitchinterval(SWITCH_S)
    NUMBERS.clear()
    for inbox in inboxes:
        inbox.cancel_join_thread()
    share = Share(index, len(inboxes))
    held = walked = 0
    try:
        while not stop.is_set():
            if not share.stack:
                batch = taken(inboxes[index])
                if batch is None:
                    with in_flight_and_walked.get_lock():
                        if in_flight_and_walked[0] == 0:
                            break
                    continue
                share.stack.extend(batch)
                held = len(batch)
            for _ in range(WALKED_AT_ONCE):
                if not share.stack:
                    break
                share.step()
            sending = {target: packed(items) for target, items in share.sending.items()}
            sent = sum(map(len, share.sending.values()))
            share.sending.clear()
            done = 0 if share.stack else held
            with in_flight_and_walked.get_lock():
                in_flight_and_walked[0] += sent - done
                in_flight_and_walked[1] += share.survey.states - walked
                over = in_flight_and_walked[1] > cap
            walked = share.survey.states
            if over:
                raise too_many(cap)
            for target, blob in sending.items():
                inboxes[target].put(blob)
    except Broken as broken:
        stop.set()
        results.put((index, None, None, str(broken), True))
        return
    except Exception:
        stop.set()
        results.put((index, None, None, traceback.format_exc(), False))
        return
    NUMBERS.clear()
    results.put((index, share.survey, share.steps, None, True))


def expand(
    survey: Survey,
    node: Fake,
    left: dict[str, int],
    path: tuple[str, ...],
    world: Read,
) -> list[tuple[Fake, dict[str, int], tuple[str, ...], Read]]:
    survey.states += 1
    options = moves(node, left)
    if not options:
        rest(survey, node, path)
        return []
    children = []
    for move, after in options:
        survey.taken[move] = survey.taken.get(move, 0) + 1
        reach = validation_reach(node, move)
        if reach is not None:
            survey.reached.add(reach)
        child = clone(node)
        try:
            act(child, move)
        except Broken as broken:
            raise Broken(f"{broken} after {(*path, move)}") from broken
        problem = stored_record_problem(child)
        if problem is not None:
            raise Broken(f"{problem} after {(*path, move)}")
        if move == "crash_mce_between" and child.died_between_slots:
            survey.reached.add(BETWEEN_SLOTS)
        if any(line.startswith("continued: Kernel ") for line in child.log):
            survey.by_itself += 1
        flow = child.state.flow
        if flow is not None and flow.bisect is not None:
            survey.bisected.add(flow.bisect.entry)
        if move in ("crash", "crash_mce", "crash_shared") and node.worker is not None and node.worker.spec.quick:
            survey.quick_crashes += 1
        if flow is not None and flow.stage is Stage.TIGHTEN and flow.one_off is not None:
            survey.tightened_after_one_off.add(flow.one_off[0])
        if move in ("crash", "crash_mce", "crash_shared") and node.worker is not None:
            survey.crashed.add(node.state.session_id)
        children.append((child, after, (*path, move), read(child, world)))
    changed = [
        reached for reached in children if reached[2][-1] in MACHINE_MOVES or reached[3].numbers != world.numbers
    ]
    if not changed:
        rest(survey, node, path)
    return changed


def stored_record_problem(fake: Fake) -> str | None:
    st = fake.db
    bad = [] if st is None else [r for r in st.cores if not r.inside(r.value, st.config.max_offset)]
    if not bad:
        return None
    r = bad[0]
    return (
        f"stored core {r.core} at {r.value} with fail bound {r.fb}, outside {st.config.max_offset}..0 or not above it"
    )


def rest(survey: Survey, node: Fake, path: tuple[str, ...]) -> None:
    leaf = node.state.lifecycle.value
    if node.state.pause is not None:
        leaf += ":" + node.state.pause.reason.value
    survey.leaves[leaf] = survey.leaves.get(leaf, 0) + 1
    if not settled(node) and not ended(node):
        raise Broken(f"the program waits in {leaf} for an event that never comes: {path}")
    if not settled(node):
        raise Broken(f"a future ends at rest in {leaf}, neither completed nor quarantined: {path}")


AT_REST = {"completed", "quarantined", "idle", "aborted", *(f"paused:{reason.value}" for reason in PauseReason)}


def left_alone(fake: Fake) -> set[int]:
    """The cores another program wrote that a paused session leaves as they are until its user takes them back."""
    paused = fake.state.lifecycle is Lifecycle.PAUSED or (fake.db is not None and fake.db.status == "paused")
    return fake.outside if paused else set()


def settled(fake: Fake) -> bool:
    if not ended(fake):
        return False
    if fake.state.lifecycle in (Lifecycle.COMPLETED, Lifecycle.QUARANTINED):
        return True
    left = left_alone(fake)
    if fake.state.lifecycle in (Lifecycle.PAUSED, Lifecycle.ABORTED):
        base = dict(fake.state.baseline)
        shaper = not fake.state.shaper or fake.shaper_outside or fake.shaper_now() == SHAPER_ZERO
        return shaper and all(
            core in left or value in (fake.bios[core], base.get(core, fake.bios[core]))
            for core, value in fake.co.items()
        )
    if fake.state.lifecycle is not Lifecycle.IDLE:
        return False
    if fake.db is None:
        return fake.co == fake.bios
    if fake.db.status == "completed":
        if fake.boot != fake.stored_boot or fake.marker == (fake.boot, fake.db.session_id):
            return fake.co == fake.bios
        table = not fake.db.shaper or fake.shaper_outside or fake.shaper_now() == table_words(fake.db.shaper)
        held = table and all(fake.co.get(core) == value for core, value in final_values(fake.db).items())
        return held or (fake.moved_from(fake.db) and fake.co == fake.bios)
    return fake.db.status == "quarantined" or all(
        core in left or value == fake.bios[core] for core, value in fake.co.items()
    )


def tiny(
    cores: int, edges: list[int], domains: int = 1, completed: tuple[Stored, ...] = (), bios: str = "A", **cfg
) -> Fake:
    fake = fresh(
        cores,
        edges,
        domains,
        max_offset=cfg.pop("max_offset", -6),
        k_1t=cfg.pop("k_1t", 2),
        wait_between_cores_s=cfg.pop("wait_between_cores_s", 0.0),
        hot_seconds=1.0,
        bisect_seconds=1.0,
        stage_seconds=(("burst", 1.0), ("warm", 1.0), ("idle", 1.0)),
        transient_window_s=1.0,
        soak_seconds=1.0,
        memory_seconds=1.0,
        **{"safety_margin": 1, **cfg},
    )
    fake.completed = completed
    fake.setup = (("bios", bios), ("curve_shaper", SHAPER_ZERO), ("kernel", "K1"), ("pbo", PBO_AT))
    start(fake, session_id=1 + len(completed))
    return fake


BALANCED = (("platform profile", "balanced"),)
BIOS_UNREAD = "unreadable: injected"

ONE_OF_EACH = {
    fault: 1
    for fault in FAULTS
    if fault
    not in (
        "profile",
        "setup",
        "kernel",
        "outside",
        "validate_told",
        "reengage",
        "program_fault",
        "start",
        "named_unowned",
        "skipped",
        "crash_mce_between",
        "stays_hot",
        "crash_mce_unowned",
        "crash_mce_away",
        "crash_committed",
        "kernel_mce_unowned",
        "mce_logged",
        "mce_theirs",
        "kernel_mce_theirs",
        "slow_stop",
        "linger_raise",
        "bios_co",
        "sleep",
        "shaper",
        "refuse_shaper",
        "bios_co_tuned",
        "fact_unread",
        "both",
        "killed",
        "suspect",
        *BETWEEN_RUNS,
        *SETUP_MOVES,
    )
}


@pytest.mark.parametrize("name", KEYED)
@pytest.mark.req("EXPLORER.key")
def test_two_worlds_that_differ_in_one_field_are_two_states(name):
    fake = tiny(2, [-3, -2])
    twin = clone(fake)
    twin.state = copy.copy(fake.state)
    assert read(twin).numbers == read(fake).numbers
    holder, _, inner = name.rpartition(".")
    object.__setattr__(
        operator.attrgetter(holder)(twin) if holder else twin,
        inner,
        (journal_row(7, 0, -1),) if name in JOURNALS else object(),
    )
    assert read(twin).numbers != read(fake).numbers


def journal_row(number: int, core: int, value: int) -> JournalRow:
    return JournalRow(number, 1, core, value, "0", None, True, True, False, "")


@pytest.mark.req("EXPLORER.key")
def test_every_field_of_the_world_and_of_the_tuner_s_state_is_in_the_key_or_left_out_with_its_reason():
    read_whole = {name for name in KEYED if "." not in name}
    assert read_whole | set(KEY_LEAVES_OUT) | {"state"} == set(field_names(Fake))
    assert {name for name in KEYED if "." in name} == {f"state.{name}" for name in field_names(SessionState)}
    assert all(KEY_LEAVES_OUT.values())


@pytest.mark.req("EXPLORER.key")
def test_a_container_is_told_apart_from_another_kind_and_from_a_value_that_holds_the_same_numbers():
    seven = numbered(7)
    told = [numbered(value) for value in ([7], {7}, {7: 7}, (7,), frozenset({7}), (seven,), frozenset({seven}))]
    assert len(set(told)) == len(told)
    assert numbered([7]) == numbered([7])


@pytest.mark.req("EXPLORER.key")
def test_two_journals_that_differ_only_in_their_row_numbers_are_one_state_and_any_other_difference_is_two():
    fake = tiny(2, [-3, -2])
    fake.journal = (journal_row(1, 0, -1), journal_row(2, 1, -2))
    renumbered = clone(fake)
    renumbered.journal = (journal_row(41, 0, -1), journal_row(42, 1, -2))
    renumbered.journal_seq = fake.journal_seq + 40
    reordered = clone(fake)
    reordered.journal = (journal_row(2, 0, -1), journal_row(1, 1, -2))
    assert read(renumbered).numbers == read(fake).numbers
    assert read(reordered).numbers != read(fake).numbers
    for world in (fake, renumbered, reordered):
        world.dead_journal, world.journal = world.journal, ()
    assert read(renumbered).numbers == read(fake).numbers
    assert read(reordered).numbers != read(fake).numbers


@pytest.mark.req("EXPLORER.key")
def test_a_world_whose_journal_numbers_start_higher_walks_every_future_step_for_step_like_the_same_world():
    low = tiny(2, [-3, -2], 2)
    high = clone(low)
    high.journal_seq += 1000
    pairs = [(low, high, {"crash": 1, "refuse": 1, "pause": 1, "total": 2})]
    walked = 0
    crashed_over_rows = False
    while pairs and walked < 3000:
        a, b, left = pairs.pop()
        walked += 1
        offered = moves(a, left)
        assert offered == moves(b, left)
        for move, after in offered:
            crashed_over_rows |= move == "crash" and bool(a.journal)
            a_next, b_next = clone(a), clone(b)
            act(a_next, move)
            act(b_next, move)
            whole = read(a_next).numbers
            assert read(b_next).numbers == whole
            assert read(a_next, read(a)).numbers == whole
            pairs.append((a_next, b_next, after))
    assert walked == 3000
    assert crashed_over_rows


@pytest.mark.req("EXPLORER.loops")
def test_a_loop_fails_the_walk_only_when_the_machine_makes_it_alone(monkeypatch):
    here = sys.modules[__name__]
    monkeypatch.setattr(here, "act", lambda fake, move: None)
    monkeypatch.setattr(here, "moves", lambda fake, budget: [("resume", budget)])
    monkeypatch.setattr(here, "settled", lambda fake: True)
    survey = explore_in_one_process(tiny(1, [-3]), {"total": 0}, cap=100)
    assert (survey.states, survey.taken, survey.leaves) == (1, {"resume": 1}, {"running": 1})
    monkeypatch.setattr(here, "moves", lambda fake, budget: [("deliver", budget)])
    with pytest.raises(Broken, match=r"a loop of the machine's own steps.*deliver"):
        explore_in_one_process(tiny(1, [-3]), {"total": 0}, cap=100)


@pytest.mark.req("EXPLORER.budget")
@pytest.mark.parametrize(
    "walk",
    [
        explore,
        explore_in_one_process,
        lambda fake, budget, cap: explore_on_cores(fake, budget, cap, processes=2),
    ],
    ids=["explore", "in one process", "on cores"],
)
def test_a_walk_refuses_a_budget_that_names_a_move_it_does_not_know(walk):
    with pytest.raises(ValueError, match="^the budget names never, no_such_fault: the walk knows no such move$"):
        walk(tiny(1, [-3]), {"no_such_fault": 1, "never": 0, "crash": 1, "total": 1}, cap=100)


@pytest.mark.req("EXPLORER.budget")
def test_every_fault_and_told_family_and_the_two_counters_are_moves_a_budget_may_name():
    budget = dict.fromkeys((*FAULTS, *TOLD, "resume", "total"), 0)
    assert explore_in_one_process(tiny(1, [-3]), budget, cap=100_000).states > 0


@pytest.mark.req("EXPLORER.resumes")
def test_a_pause_that_comes_back_after_every_resume_ends_the_future_after_the_user_s_resumes(monkeypatch):
    def paused_again(fake: Fake, move: str) -> None:
        fake.epoch += 1

    here = sys.modules[__name__]
    monkeypatch.setattr(here, "act", paused_again)
    monkeypatch.setattr(here, "resumable", lambda fake: True)
    monkeypatch.setattr(here, "settled", lambda fake: True)
    fake = tiny(1, [-3])
    fake.new_process()
    survey = explore_in_one_process(fake, {"total": 0}, cap=100)
    assert survey.taken == {"resume": USER_RESUMES}


@pytest.mark.req("EXPLORER.rest")
def test_a_move_that_changes_nothing_but_the_budget_is_not_walked_on(monkeypatch):
    here = sys.modules[__name__]
    monkeypatch.setattr(here, "act", lambda fake, move: None)
    monkeypatch.setattr(here, "settled", lambda fake: True)
    fake = tiny(1, [-3])
    fake.new_process()
    assert explore_in_one_process(fake, {"press": 3, "total": 3}, cap=100).states == 1


@pytest.mark.req("EXPLORER.rest", "VERDICT.46")
@pytest.mark.parametrize(
    ("how", "by_another", "rests"),
    [
        ("paused", True, True),
        ("paused and closed", True, True),
        ("paused", False, False),
        ("paused and closed", False, False),
        ("aborted", True, False),
    ],
)
def test_only_a_paused_session_rests_over_a_core_another_program_wrote_and_none_over_a_value_of_its_own(
    how, by_another, rests
):
    fake = tiny(2, [-3, -2])
    fake.post(Abort() if how == "aborted" else PauseRequest())
    core = fake.state.baseline[0][0]
    if how == "paused and closed":
        fake.new_process()
    assert settled(fake)
    fake.co[core] = fake.config.max_offset - 1
    if by_another:
        fake.outside.add(core)
    assert settled(fake) is rests


@pytest.mark.req("EXPLORER.rest")
def test_a_future_whose_every_outside_move_changes_nothing_is_judged_at_rest(monkeypatch):
    here = sys.modules[__name__]
    monkeypatch.setattr(here, "act", lambda fake, move: None)
    monkeypatch.setattr(here, "moves", lambda fake, budget: [("resume", budget), ("press:start", budget)])
    with pytest.raises(Broken, match="the program waits in running for an event that never comes"):
        explore_in_one_process(tiny(1, [-3]), {"total": 0}, cap=100)


@pytest.mark.req("EXPLORER.loops")
def test_a_loop_of_the_machine_s_own_steps_fails_the_walk_when_the_walk_first_enters_it_by_a_resume(monkeypatch):
    def toggled(fake: Fake, move: str) -> None:
        fake.epoch = 1 - fake.epoch

    def offered(fake: Fake, budget: dict[str, int]) -> list[tuple[str, dict[str, int]]]:
        return [("resume", budget), ("deliver", budget)] if fake.epoch == 0 else [("deliver", budget)]

    monkeypatch.setattr(sys.modules[__name__], "moves", offered)
    monkeypatch.setattr(sys.modules[__name__], "act", toggled)
    with pytest.raises(Broken, match=r"a loop of the machine's own steps.*deliver"):
        explore_in_one_process(tiny(1, [-3]), {"total": 0}, cap=100)


@pytest.mark.req("EXPLORER.loops")
def test_a_machine_that_runs_on_by_itself_stops_the_walk_past_the_longest_run(monkeypatch):
    def counted(fake: Fake, move: str) -> None:
        fake.epoch += 1

    monkeypatch.setattr(sys.modules[__name__], "moves", lambda fake, budget: [("fire", budget)])
    monkeypatch.setattr(sys.modules[__name__], "act", counted)
    with pytest.raises(Broken, match=f"the machine ran {LONGEST_RUN + 1} steps by itself"):
        explore_in_one_process(tiny(1, [-3]), {"total": 0}, cap=10 * LONGEST_RUN)


@pytest.mark.req("EXPLORER.loops")
def test_the_longest_run_of_the_machine_s_own_steps_is_read_from_the_whole_graph():
    chain = OwnSteps()
    for number in range(LONGEST_RUN):
        chain.add(number, number + 1, "running steady deliver")
    assert judge_own_steps(chain) == LONGEST_RUN
    chain.add(LONGEST_RUN, LONGEST_RUN + 1, "running steady deliver")
    with pytest.raises(Broken, match=f"the machine ran {LONGEST_RUN + 1} steps by itself"):
        judge_own_steps(chain)


@pytest.mark.req("EXPLORER.loops")
def test_the_steps_of_two_walk_processes_are_one_graph_and_a_loop_names_only_its_own_steps():
    mine, theirs = OwnSteps(), OwnSteps()
    mine.add(0, 2, "running steady fire")
    mine.add(2, 1, "running live1 fire")
    theirs.add(1, 3, "running live1 deliver")
    mine.extend(theirs)
    assert judge_own_steps(mine) == 3
    theirs.add(3, 2, "running steady deliver")
    looped = OwnSteps()
    looped.add(0, 2, "running steady fire")
    looped.add(2, 1, "running live1 fire")
    looped.extend(theirs)
    with pytest.raises(Broken, match="rest: running live1 fire -> running live1 deliver -> running steady deliver$"):
        judge_own_steps(looped)
    mine.add(0, 3, "running steady fire")
    with pytest.raises(ValueError, match="^state 0 takes two steps of its own$"):
        judge_own_steps(mine)


def calls(path: Path) -> list[ast.Call]:
    return [node for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Call)]


def built_fields(kind: type) -> set[str]:
    named: set[str] = set()
    for path in (Path(_tuner_world.__file__), Path(__file__)):
        for call in calls(path):
            name = call.func.id if isinstance(call.func, ast.Name) else None
            if name == kind.__name__:
                named |= set(field_names(kind)[: len(call.args)])
            if name == kind.__name__:
                named |= {word.arg for word in call.keywords if word.arg is not None}
    return named | {name.partition(".")[2] for name in GIVEN_BY_MOVES if name.partition(".")[0] == kind.__name__}


GIVEN_BY_MOVES = {"Report.program_faults": "program_fault"}


def test_every_value_a_move_gives_is_given_by_a_move_the_walk_has():
    assert set(GIVEN_BY_MOVES.values()) <= set(FAULTS)


def read_by_the_machine() -> set[str]:
    machine = Path(session_module.__file__).parent
    return {
        node.attr
        for path in machine.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute)
    }


def events_built(paths: typing.Iterable[Path]) -> set[str]:
    named = set()
    for path in paths:
        for call in calls(path):
            func = call.func
            named.add(func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else "")
    return named & {kind.__name__ for kind in typing.get_args(Event)}


@pytest.mark.req("EXPLORER.inputs")
def test_every_event_the_program_sends_the_tuner_is_sent_by_the_simulated_world():
    program = Path(session_module.__file__).parents[2]
    sent = events_built(path for path in program.rglob("*.py") if "machine" not in path.parts)
    assert sent - events_built([Path(_tuner_world.__file__), Path(__file__)]) == set()
    assert {"Start", "Resume", "WorkerReported", "KernelLogRead", "InternalError"} <= sent


@pytest.mark.parametrize("kind", (World, Report, Evidence, *typing.get_args(Event)), ids=lambda kind: kind.__name__)
@pytest.mark.req("EXPLORER.inputs")
def test_every_field_the_tuner_reads_is_given_by_the_simulated_world_or_named_as_a_lie(kind):
    lied = {name.partition(".")[2] for name in LIES if name.partition(".")[0] == kind.__name__}
    assert set(field_names(kind)) & read_by_the_machine() - built_fields(kind) - lied == set()


WALK_COVERAGE = Path(__file__).with_name("walk-coverage.toml")


@pytest.mark.req("EXPLORER.coverage")
def test_every_line_the_walk_may_skip_is_named_with_its_reason_and_still_names_a_line():
    settings = tomllib.loads(WALK_COVERAGE.read_text())
    report = settings["tool"]["coverage"]["report"]
    machine = [*Path(session_module.__file__).parent.glob("*.py"), Path(orders_module.__file__)]
    texts = [path.read_text() for path in machine]
    for skipped, why in (("exclude_also", "unreachable"), ("partial_also", "one_way")):
        patterns, reasons = report[skipped], settings["walk"][why]
        assert patterns == list(reasons)
        assert all(reasons.values())
        assert [pattern for pattern in patterns if not any(re.search(pattern, text, re.M) for text in texts)] == []


@pytest.mark.parametrize("family", sorted(TOLD))
@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_every_outside_input_comes_to_rest_and_breaks_no_rule(family):
    budget = {family: 1, "crash": 1, "crash_mce": 1, "pause": 1, "setup": 1, "total": 2}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert {name for name in TOLD[family] if survey.taken.get(f"{family}:{name}", 0) == 0} == set()


@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_a_lie_told_before_a_press_comes_to_rest_and_breaks_no_rule():
    survey = explore(tiny(1, [-3]), {"lie": 1, "press": 1, "crash": 1, "setup": 1, "total": 3}, cap=3_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_a_session_hinted_by_a_completed_one_with_no_usable_value_comes_to_rest():
    done = tiny(2, [-3, -2], 2)
    run_to_rest(done, 10_000)
    zeroed = replace(done.db, cores=tuple(replace(r, value=0) for r in done.db.cores))
    survey = explore(tiny(2, [-3, -2], 2, completed=(zeroed,)), {"crash": 1, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_a_session_that_cools_between_cores_comes_to_rest():
    fake = tiny(2, [-3, -2], 2, wait_between_cores_s=1.0)
    survey = explore(fake, {"lie": 1, "hot": 1, "total": 2}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.parametrize(
    ("cores", "edges", "budget", "cfg"),
    [
        (2, [-3, -2], {"thermal": 1, "total": 1}, {"thermal_retries": 0}),
        (2, [-3, -2], {"apparatus": 1, "total": 1}, {"apparatus_retries": 0}),
        (2, [-3, -2], {"unblamed": 2, "total": 2}, {}),
        (2, [-3, -2], {"refuse": 1, "abort": 1, "pause": 1, "total": 3}, {}),
        (1, [-3], {"dbfail": 2, "press": 1, "total": 3}, {}),
        (2, [-3, -2], {"crash": 1, "lie": 1, "total": 2}, {"memory": False}),
        (
            3,
            [-1, -1, -1],
            {"crash": 1, "total": 1},
            {"start_failure_threshold": 2, "starts": ((0, -3), (1, -3), (2, -3))},
        ),
        (1, [-3], {"crash": 2, "press": 1, "total": 3}, {}),
        (1, [-3], {"pause": 1, "setup": 1, "profile": 1, "continue": 1, "total": 4}, {}),
        (1, [-3], {"pause": 1, "setup": 1, "lie": 1, "continue": 1, "restart": 1, "total": 4}, {}),
        (1, [-3], {"dbfail": 1, "close": 1, "total": 2}, {}),
        (1, [-3], {"pause": 1, "setup": 1, "continue": 1, "press": 1, "total": 4}, {}),
        (1, [-3], {"pause": 1, "profile": 2, "press": 1, "total": 4}, {}),
        (2, [-3, -2], {"profile": 1, "validate": 1, "total": 2}, {}),
        (1, [-3], {"kernel": 1, "lie": 2, "validate": 1, "total": 4}, {}),
        (1, [-6], {"crash": 1, "total": 1}, {"walk_budget_s": 1.0}),
        (1, [-1], {"crash": 1, "total": 1}, {"coarse_step": 1}),
        (1, [-3], {"false_fail": 1, "crash_mce_between": 1, "lie": 1, "total": 3}, {}),
        (1, [-3], {"pause": 1, "outside": 1, "kernel_mce": 1, "lie": 1, "total": 4}, {}),
        (1, [-3], {"pause": 1, "outside": 1, "kernel_mce_theirs": 1, "total": 3}, {}),
        (1, [-3], {"pause": 1, "outside": 1, "mce_theirs": 1, "crash": 1, "total": 4}, {}),
        (2, [-3, -2], {"outside": 1, "mce_theirs": 1, "mce_logged": 1, "kernel": 1, "total": 4}, {}),
        (
            3,
            [-3, 0, -2],
            {"crash_mce_unowned": 1, "pause": 1, "kernel_mce_unowned": 1, "total": 2},
            {"selected": (0, 1)},
        ),
        (1, [-3], {"pause": 1, "outside": 1, "mce_logged": 1, "lie": 1, "total": 3}, {}),
        (1, [-3], {"refuse": 1, "mce_logged": 1, "total": 2}, {}),
        (1, [-3], {"slow_stop": 1, "abort": 1, "close": 1, "pause": 1, "linger_raise": 1, "total": 3}, {}),
        (2, [-1, -1], {"crash": 3, "total": 3}, {}),
        (3, [-3, 0, -2], {"pause": 1, "bios_co": 1, "press": 1, "total": 3}, {"selected": (0, 1)}),
        (2, [-3, -2], {"sleep": 1, "total": 1}, {}),
        (2, [-3, -2], {"slept": 1, "outside": 1, "total": 2}, {}),
        (1, [-3], {"shaper": 1, "press": 1, "total": 2}, {}),
        (1, [-3], {"shaper": 1, "profile": 1, "continue": 1, "restart": 1, "total": 3}, {}),
        (1, [-3], {"bios_co_tuned": 1, "kernel": 1, "profile": 1, "total": 3}, {}),
        (2, [-3, -2], {"fact_unread": 1, "total": 1}, {}),
        (1, [-3], {"pause": 1, "setup": 1, "fact_unread": 1, "continue": 1, "restart": 1, "total": 4}, {}),
        (1, [-3], {"pause": 1, "setup": 1, "continue": 1, "total": 3}, {"bios": BIOS_UNREAD}),
        (1, [0], {"false_fail": 1, "dbfail": 1, "total": 2}, {}),
        (3, [-3, 0, -2], {"bios_co": 1, "press": 1, "total": 2}, {"selected": (0, 1)}),
        (1, [-3], {"pause": 1, "mce_logged": 1, "kernel": 1, "total": 3}, {}),
        (2, [-3, -2], {"thermal": 1, "stays_hot": 1, "lie": 1, "total": 3}, {"cool_min_s": 1.0, "cool_cap_s": 3.0}),
        (1, [-6], {"crash": 3, "co_range_unknown": 1, "reengage": 1, "total": 5}, {"starts": ((0, -5),)}),
        (1, [-3], {"pause": 1, "outside": 1, "app": 1, "press": 1, "total": 4}, {}),
        (1, [-3], {"pause": 1, "outside": 1, "sleep": 1, "dbfail": 1, "total": 3}, {}),
        (1, [-3], {"dbfail": 1, "suspect": 2, "crash": 1, "total": 3}, {}),
        (1, [-3], {"dbfail": 1, "slow_stop": 1, "pause": 1, "crash": 1, "total": 4}, {}),
        (1, [-3], {"crash_writing": 2, "false_fail": 1, "total": 2}, {}),
        (2, [-3, -2], {"crash_writing": 1, "total": 1}, {}),
        (2, [-3, -2], {"crash_stored": 1, "total": 1}, {}),
        (1, [-3], {"crash_writing": 1, "crash_stored": 1, "total": 2}, {}),
        (1, [-3], {"crash_mce": 1, "dbfail": 1, "total": 2}, {}),
        (1, [-3], {"crash_shared": 1, "dbfail": 1, "total": 2}, {}),
        (1, [-3], {"killed": 1, "scalar": 1, "dbfail": 1, "abort": 1, "total": 4}, {}),
        (1, [-3], {"killed": 1, "mce_logged": 1, "bios_co_tuned": 1, "sleep": 1, "total": 4}, {}),
        (1, [0], {"false_fail": 1, "dbfail": 2, "abort": 1, "total": 4}, {}),
        (2, [-3, -2], {"killed_stored": 1, "total": 1}, {}),
        (2, [-3, -2], {"outside": 1, "crash_mce_away": 1, "total": 2}, {}),
        (1, [-3], {"outside": 1, "validate": 1, "validate_told": 1, "total": 3}, {}),
        (1, [-3], {"outside": 1, "mce_logged": 1, "kernel": 1, "total": 3}, {}),
        (1, [-7], {"crash_committed": 1, "total": 1}, {"max_offset": -10}),
        (2, [-3, -2], {"crash_committed": 1, "total": 1}, {}),
        (1, [-6], {"pause": 1, "mce_late": 1, "false_fail": 1, "total": 3}, {}),
        (1, [-6], {"crash": 1, "pause": 1, "mce_late": 1, "false_fail": 1, "total": 4}, {}),
        (2, [-3, -2], {"dbfail": 1, "mce_late": 1, "false_fail": 1, "total": 3}, {}),
        (1, [-3], {"killed": 1, "read_fails": 1, "abort": 1, "crash": 1, "total": 3}, {}),
        (1, [-3], {"outside": 1, "killed": 1, "read_fails": 1, "total": 3}, {}),
        (1, [-3], {"killed_stored": 1, "lie": 1, "total": 2}, {}),
        (2, [-1, -1], {"false_fail": 1, "skipped": 1, "total": 2}, {}),
        (3, [-1, -1, 0], {"false_fail": 1, "named_unowned": 1, "total": 2}, {"selected": (0, 1)}),
    ],
)
@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_each_rare_scenario_comes_to_rest_and_breaks_no_rule(cores, edges, budget, cfg):
    survey = explore(tiny(cores, edges, 2, **cfg), budget, cap=3_000_000)
    assert set(survey.leaves) <= AT_REST


def validated_with_a_core_at_stock() -> Fake:
    fake = tiny(3, [-3, 0, -2], 2, endurance=True, endurance_window_s=2.0, selected=(0, 1))
    run_to_rest(fake, 10_000)
    return fake


@pytest.mark.req("EXPLORER.inputs")
@pytest.mark.parametrize(
    ("made", "path"),
    [
        pytest.param(
            lambda: tiny(1, [-3], 1),
            ("fire", "pause", "killed_stored", "resume", "fire", "fire"),
            id="a test fails after pause was pressed and the tuner is killed",
        ),
        pytest.param(
            validated_with_a_core_at_stock,
            ("validate", "fire", "deliver", "fire", "dbfail", "mce_other", "resume"),
            id="a passed test's machine check on another core and a database failure",
        ),
        pytest.param(
            lambda: tiny(1, [-3], 2),
            ("fire", "dbfail", "suspect", "resume", "fire", "fire", "suspect"),
            id="a suspect whose state the database lost and a second one",
        ),
        pytest.param(
            lambda: tiny(1, [-3], 2),
            ("fire", "crash", "read_fails", "abort", "resume", "fire", "deliver"),
            id="a crash an abort could not read",
        ),
        pytest.param(
            lambda: tiny(2, [-3, -2], 2),
            (*("fire", "deliver") * 2, "fire", "dbfail", "mce_other", "mce_logged", "resume"),
            id="a machine check in a lost test's row and in the kernel log",
        ),
        pytest.param(
            lambda: tiny(2, [-3, -2], 2),
            (*("fire", "deliver") * 2, "fire", "dbfail", "mce_other", "mce_logged", "crash", "resume"),
            id="the same read after the machine crashed",
        ),
    ],
)
def test_a_path_no_walk_takes_or_one_once_broke_on_breaks_no_rule(made, path):
    fake = made()
    for move in path:
        act(fake, move)


@pytest.mark.req("SUSPECT.explorer", "EXPLORER.inputs")
def test_every_future_of_two_suspects_on_a_cpu_with_a_core_at_stock_comes_to_rest_and_breaks_no_rule():
    survey = explore(tiny(2, [-3, 0], 2), {"suspect": 2, "total": 2}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_a_cpu_whose_all_core_load_fails_at_stock_comes_to_rest():
    fake = tiny(2, [-3, -2], 2)
    fake.edges_hot = {0: 1, 1: 1}
    survey = explore(fake, {"crash": 1, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST


@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_a_cpu_whose_facts_change_between_two_runs_of_the_program_comes_to_rest():
    budget = {**{fact: 1 for fact in BETWEEN_RUNS}, "crash": 1, "pause": 1, "total": 2}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert {fact for fact in BETWEEN_RUNS if survey.taken.get(fact, 0) == 0} == set()


class StuckWorld(Fake):
    def deliver(self, report: Report | None = None) -> None:
        return

    def fire(self) -> None:
        return


class RunawayWorld(Fake):
    def deliver(self, report: Report | None = None) -> None:
        self.epoch += 1

    def fire(self) -> None:
        self.epoch += 1


class DyingWorld(Fake):
    def deliver(self, report: Report | None = None) -> None:
        os._exit(3)

    def fire(self) -> None:
        os._exit(3)


class UnpackableWorld(Fake):
    def deliver(self, report: Report | None = None) -> None:
        self.fire()

    def fire(self) -> None:
        self.marker = lambda: None
        self.now += OWNED_FOR_S


HELD_S = 60.0


class HeldWorld(Fake):
    def deliver(self, report: Report | None = None) -> None:
        if self.now > 3 * OWNED_FOR_S:
            try:
                os.close(os.open(self.hold, os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                raise Broken("found while another walk process is held") from None
            time.sleep(HELD_S)
        super().deliver(report)


def recast(fake: Fake, kind: type[Fake]) -> Fake:
    return kind(**{name: getattr(fake, name) for name in field_names(Fake)})


@pytest.mark.req("EXPLORER.loops", "EXPLORER.parallel")
def test_both_walks_fail_on_a_machine_that_loops_or_runs_on_by_itself():
    for walk in (explore_in_one_process, functools.partial(explore_on_cores, processes=4)):
        with pytest.raises(Broken, match=r"a loop of the machine's own steps"):
            walk(recast(tiny(1, [-3]), StuckWorld), {"total": 0}, cap=100)
        with pytest.raises(Broken, match=f"the machine ran {LONGEST_RUN + 1} steps by itself"):
            walk(recast(tiny(1, [-3]), RunawayWorld), {"total": 0}, cap=10 * LONGEST_RUN)


@pytest.mark.req("EXPLORER.parallel")
def test_a_walk_process_that_dies_or_cannot_send_a_state_ends_the_walk_with_its_reason():
    with pytest.raises(RuntimeError, match=r"walk process \d+ ended with code 3 before it reported"):
        explore_on_cores(recast(tiny(1, [-3]), DyingWorld), {"total": 0}, cap=100, processes=4)
    with pytest.raises(RuntimeError, match=r"(?i)pickle"):
        explore_on_cores(recast(tiny(1, [-3]), UnpackableWorld), {"total": 0}, cap=100, processes=4)


@pytest.mark.req("EXPLORER.parallel")
def test_a_walk_on_every_core_ends_at_its_first_broken_rule_while_another_walk_process_is_held(tmp_path):
    fake = recast(tiny(2, [-3, -2], 2), HeldWorld)
    fake.hold = str(tmp_path / "held")
    began = time.monotonic()
    with pytest.raises(Broken, match="found while another walk process is held"):
        explore_on_cores(fake, {**ONE_OF_EACH, "total": 1}, cap=2_000_000, processes=4)
    assert time.monotonic() - began < HELD_S / 2


@pytest.mark.req("EXPLORER.memory")
def test_a_walk_holds_a_state_in_under_one_and_a_half_kib():
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        NUMBERS.clear()
        gc.collect()
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        survey = explore_in_one_process(tiny(2, [-3, -2], 2), {"crash": 1, "pause": 1, "total": 1}, cap=2_000_000)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()
    assert survey.states > 5000
    assert peak / survey.states < 1.5 * 1024
    assert NUMBERS == {}


@pytest.mark.req("EXPLORER.parallel")
def test_the_walk_on_every_core_finds_exactly_what_the_walk_in_one_process_finds():
    budget = {**ONE_OF_EACH, "total": 1}
    one = explore_in_one_process(tiny(2, [-6, -1]), budget, cap=2_000_000)
    every = explore_on_cores(tiny(2, [-6, -1]), budget, cap=2_000_000, processes=4)
    assert every == one
    assert one.states > 1000
    assert one.own_steps > 1000
    assert one.longest_own_run > 0


@pytest.mark.req("EXPLORER.parallel")
def test_a_walk_that_finds_every_slot_taken_walks_in_its_own_process_at_once(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    cores = len(os.sched_getaffinity(0))
    taken = [
        (tmp_path / f"corecycler-walk-{index}.lock").open("a")
        for index in range(cores // min(cores, PROCESSES_PER_WALK))
    ]
    budget = {"crash": 1, "total": 1}
    try:
        for handle in taken:
            fcntl.flock(handle, fcntl.LOCK_EX)
        alone = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    finally:
        for handle in taken:
            handle.close()
    assert alone == explore_in_one_process(tiny(2, [-3, -2], 2), budget, cap=2_000_000)


@pytest.mark.req("EXPLORER.parallel")
def test_the_walk_on_every_core_stops_where_the_walk_in_one_process_stops():
    budget = {**ONE_OF_EACH, "total": 1}
    for walk in (explore_in_one_process, functools.partial(explore_on_cores, processes=4)):
        with pytest.raises(Broken, match="more than 500 reachable states"):
            walk(tiny(2, [-6, -1]), budget, cap=500)


@pytest.mark.parametrize(
    ("cores", "edges", "domains", "total", "stacks"),
    [
        (1, [-3], 1, 2, ()),
        (2, [-2, 0], 2, 2, ()),
        (2, [-6, -1], 1, 1, ()),
        (2, [-3, -3], 2, 1, (((0, 1), (0, 1), 4),)),
        (3, [-2, -2, -2], 2, 1, (((0, 2), (0, 2), 3),)),
        (3, [-2, -2, -1], 2, 1, (((0, 1), (0, 1), 3),)),
        (2, [0, -3], 2, 1, (((0,), (0, 1), 2),)),
    ],
)
@pytest.mark.req(
    "ALLCORE.failed_vector.explorer",
    "C17",
    "D5",
    "K47",
    "L00.e",
    "L04.c.fb",
    "L04.g",
    "L09.G1",
    "L09.G2.group",
    "L09.a",
    "L09.g",
    "Q6",
    "RESIDENCY",
    "TERMS.room",
)
def test_every_future_of_a_tiny_cpu_ends_completed_or_quarantined_and_breaks_no_rule(
    cores, edges, domains, total, stacks
):
    fake = tiny(cores, edges, domains)
    fake.stacks = stacks
    survey = explore(fake, {**ONE_OF_EACH, "total": total}, cap=3_000_000)
    assert survey.states > 100
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.parametrize(
    ("edges", "hot", "transient", "endurance", "names"),
    [
        ([-3, -2], {0: -2, 1: -2}, None, False, False),
        ([-3, -2], None, {0: -2, 1: -1}, False, False),
        ([-3, -2], None, None, True, False),
        ([-3, -2], {0: -2, 1: -2}, None, False, True),
        ([-3, -2], None, {0: -2, 1: -1}, True, True),
        ([-5, -6], None, {0: -5, 1: -2}, False, False),
        ([-3, -2], {0: 0, 1: -2}, None, False, True),
    ],
)
@pytest.mark.req("D24", "L00.g")
def test_every_future_of_a_cpu_whose_all_core_loads_fail_reaches_a_rest(edges, hot, transient, endurance, names):
    fake = tiny(2, edges, 2, endurance=endurance, endurance_window_s=2.0)
    fake.names_cores = names
    fake.edges_hot = hot
    fake.edges_transient = transient
    survey = explore(fake, {**ONE_OF_EACH, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("D24", "L00.g")
def test_every_future_of_a_cpu_that_fails_only_the_long_load_it_names_reaches_a_rest():
    fake = tiny(2, [-3, -2], 2, endurance=True, endurance_window_s=2.0)
    fake.names_cores = True
    fake.edges_endurance = {0: -1, 1: -2}
    survey = explore(fake, {**ONE_OF_EACH, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.parametrize(
    ("edges", "memory"), [([-3, -2], {0: 1, 1: -2}), ([-3], {0: 1}), ([-3, -2, -2], {0: 1, 1: 1, 2: -1})]
)
@pytest.mark.req("EXPLORER.inputs")
def test_every_future_of_a_cpu_whose_memory_load_fails_a_core_at_stock_comes_to_rest(edges, memory):
    fake = tiny(len(edges), edges, 2)
    fake.edges_memory = memory
    survey = explore(fake, {"crash": 1, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST


@pytest.mark.parametrize("faults", [("false_fail",), ("unblamed",), ("crash",), ("false_fail", "dbfail")])
@pytest.mark.req("SOAK.bisect.explorer")
def test_every_future_of_an_unnamed_soak_failure_bisects_it_and_completes_short_of_the_failed_vector(faults):
    budget = {**dict.fromkeys(faults, 1), "total": len(faults)}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert Stage.SOAK in survey.bisected
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("SOAK.bisect.explorer", "VERDICT.47")
def test_no_future_of_a_database_failure_alone_bisects_a_result_that_was_no_failure():
    survey = explore(tiny(2, [-3, -2], 2), {"dbfail": 1, "total": 1}, cap=2_000_000)
    assert survey.bisected == set()
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("D116.explorer")
def test_every_future_of_a_soak_failure_whose_bisection_fails_in_two_groups_completes_short_of_both():
    fake = tiny(3, [-3, -3, -3], 2)
    while fake.worker is None or fake.worker.spec.load is not Load.SOAK:
        assert fake.progress()
    survey = explore(fake, {"false_fail": 3, "total": 3}, cap=2_000_000)
    assert Stage.SOAK in survey.bisected
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("D118.explorer")
@pytest.mark.parametrize("stage", [Stage.SOAK, Stage.LIVE1])
def test_no_future_of_three_crashes_from_a_soak_watch_or_a_first_live1_test_completes_past_a_failed_group(stage):
    fake = tiny(3, [-3, -3, -3], 2)
    while fake.worker is None or fake.worker.spec.stage is not stage:
        assert fake.progress()
    survey = explore(fake, {"crash": 3, "total": 3}, cap=2_000_000)
    assert stage in survey.bisected
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("ALLCORE.bisect.crash.explorer")
def test_every_future_of_a_crash_inside_a_quick_group_runs_the_rest_of_its_bisection_at_full_length():
    fake = tiny(3, [-4, -4, -4], 2)
    fake.edges_hot = {0: 0, 1: 0, 2: 0}
    survey = explore(fake, {"crash": 1, "crash_mce": 1, "crash_shared": 1, "total": 1}, cap=2_000_000)
    assert survey.quick_crashes > 0
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("L18.d.4.3b.between.explorer")
def test_no_dead_boot_between_the_slots_of_an_all_core_bisection_moves_a_core_that_sat_at_its_baseline():
    fake = tiny(2, [-4, -4], 2)
    fake.edges_hot = {0: 0, 1: 0}
    survey = explore(fake, {"crash_mce_between": 1, "total": 1}, cap=2_000_000)
    assert BETWEEN_SLOTS in survey.reached
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("L18.d.4.3b.between.explorer")
def test_no_dead_boot_after_the_stock_slot_of_a_live1_begun_bisection_moves_a_core_that_sat_at_its_baseline():
    fake = tiny(2, [-4, -4], 2)
    while fake.worker is None or fake.worker.spec.stage is not Stage.LIVE1:
        assert fake.progress()
    fake.crash()
    fake.post(Resume(1))
    while fake.worker is None:
        assert fake.progress()
    assert (fake.state.flow.bisect.entry, dict(fake.worker.spec.vector)) == (Stage.LIVE1, {0: 0, 1: 0})
    fake.deliver()
    survey = explore(fake, {"crash_mce_between": 1, "total": 1}, cap=2_000_000)
    assert BETWEEN_SLOTS in survey.reached
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("L12.failed.explorer", "L12.window.explorer")
def test_no_future_tightens_at_or_past_an_all_core_vector_whose_failure_was_a_one_off():
    survey = explore(tiny(2, [-4, -3], 2), {"false_fail": 1, "total": 1}, cap=2_000_000)
    assert {Stage.STEADY, Stage.TRANSIENT} <= survey.tightened_after_one_off
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.parametrize("stage", [Stage.SEARCH, Stage.STEADY])
@pytest.mark.req("L18.c.marker.explorer")
def test_no_future_of_an_aborted_database_failure_reads_its_lost_verdict_into_a_later_crash(stage):
    fake = tiny(2, [-3, -2], 2)
    while fake.worker is None or fake.worker.spec.stage is not stage:
        assert fake.progress()
    fake.faults.fail_commits = 1
    fake.deliver()
    assert fake.state.pause.reason is PauseReason.DATABASE
    fake.post(Abort())
    survey = explore(fake, {"start": 1, "crash": 1, "total": 2}, cap=2_000_000)
    assert survey.crashed == {1, 2}
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


def test_every_future_of_a_cpu_whose_memory_lanes_fail_reaches_a_rest():
    fake = tiny(2, [-3, -2], 2)
    fake.edges_memory = {0: -2, 1: -1}
    survey = explore(fake, {**ONE_OF_EACH, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


LIVE1_DONE = "a dead boot after the last LIVE1 test"
OWED_SKIP = "a skipped MEMORY test it owes"
STOCK_RECORD = "a machine check at a stock core"


@pytest.mark.parametrize(
    ("faults", "reach"),
    [
        pytest.param(("crash", "abort"), {LIVE1_DONE}, id="a dead boot after LIVE1 then an abort"),
        pytest.param(("named_unowned", "skipped"), {OWED_SKIP}, id="a memory failure at a core not owned then a skip"),
        pytest.param(("mce_other", "abort"), {STOCK_RECORD}, id="a stock core's machine check then an abort"),
        pytest.param(
            (*ONE_OF_EACH, "named_unowned", "skipped"), {LIVE1_DONE, OWED_SKIP, STOCK_RECORD}, id="every routine fault"
        ),
    ],
)
@pytest.mark.req("L30.e.explorer")
def test_every_future_of_a_validation_with_two_faults_left_completes_owing_nothing_and_aborts_only_owing(faults, reach):
    fake = tiny(3, [-3, 0, -2], 2, endurance=True, endurance_window_s=2.0, selected=(0, 1))
    run_to_rest(fake, 10_000)
    survey = explore(fake, {**dict.fromkeys(faults, 1), "validate": 1, "total": 3}, cap=2_000_000)
    assert reach <= survey.reached
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


def completed_parent(cores: int = 2, edges: tuple[int, ...] = (-3, -2), **cfg) -> Fake:
    fake = tiny(cores, list(edges), 2, **cfg)
    run_to_rest(fake, 10_000)
    assert fake.db.status == "completed"
    return fake


def proving(fake: Fake) -> Fake:
    act(fake, "both")
    assert fake.state.lifecycle is Lifecycle.RUNNING
    return fake


@pytest.mark.parametrize(
    ("budget", "started"),
    [
        pytest.param({**ONE_OF_EACH, "total": 1}, True, id="every routine fault while it proves"),
        pytest.param({"refuse_shaper": 1, "pause": 1, "crash": 1, "total": 2}, True, id="a refused Shaper write"),
        pytest.param({"shaper": 1, "pause": 1, "crash": 1, "total": 2}, True, id="another tool moves the Shaper"),
        pytest.param(
            {"validate": 1, "kernel": 1, "abort": 1, "shaper": 1, "total": 3}, True, id="its table validated again"
        ),
        pytest.param(
            {"setup": 1, "kernel": 1, "pause": 1, "continue": 1, "restart": 1, "total": 3},
            True,
            id="carried onto a new setup",
        ),
        pytest.param({"crash": 3, "total": 3}, True, id="three dead boots"),
        pytest.param({"killed": 1, "shaper": 1, "setup": 1, "total": 2}, True, id="its driver killed in this boot"),
        pytest.param({"both": 2, "pause": 1, "abort": 1, "total": 3}, True, id="a start over a held or ended one"),
        pytest.param({"both": 1, "lie": 1, "total": 2}, False, id="a lie told at its start"),
        pytest.param(
            {"both": 1, "shaper": 1, "profile": 1, "setup": 1, "co_range_unknown": 1, "total": 2},
            False,
            id="a parent whose setup moved",
        ),
    ],
)
@pytest.mark.req("A2.both.explorer")
def test_every_future_of_a_both_session_comes_to_rest_and_breaks_no_rule(budget, started):
    fake = completed_parent()
    if started:
        proving(fake)
    survey = explore(fake, budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert (survey.taken.get("refuse_shaper", 0) > 0) is ("refuse_shaper" in budget)


@pytest.mark.parametrize(
    ("cores", "edges", "cfg", "shaper"),
    [
        pytest.param(2, (-3, -2), {}, NO_SHAPER, id="a CPU without a Curve Shaper"),
        pytest.param(3, (-3, 0, -2), {"selected": (0, 1)}, SHAPER_ZERO, id="a parent that left a core out"),
    ],
)
@pytest.mark.req("A2.both.explorer")
def test_every_future_of_a_both_start_on_a_parent_it_cannot_prove_comes_to_rest(cores, edges, cfg, shaper):
    fake = completed_parent(cores, edges, **cfg)
    fake.setup = tuple(sorted({**dict(fake.setup), "curve_shaper": shaper}.items()))
    survey = explore(fake, {"both": 1, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert survey.taken["both"] > 0


@pytest.mark.req("L30.e.moved")
@pytest.mark.parametrize("moved", ["kernel", "profile", "fact_unread"])
def test_no_future_of_a_validation_aborted_on_a_moved_setup_sends_its_values_onto_it(moved):
    fake = tiny(2, [-3, -2], 2)
    run_to_rest(fake, 10_000)
    survey = explore(fake, {moved: 1, "validate": 1, "abort": 1, "pause": 1, "total": 3}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert survey.taken["abort"] > 0


@pytest.mark.req("KERNEL.explorer")
def test_no_future_runs_a_test_on_a_setup_changed_while_the_session_was_away():
    budget = {"setup": 2, "kernel": 1, "pause": 2, "crash": 1, "close": 1, "abort": 1, "validate": 1, "total": 2}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert survey.by_itself > 0


@pytest.mark.req("KERNEL.explorer", "L00.f", "L24.g", "L24.l24b.laws")
def test_a_session_continued_or_restarted_on_a_new_setup_never_runs_its_parent_again():
    budget = {"setup": 1, "kernel": 1, "pause": 1, "crash": 1, "continue": 1, "restart": 1, "total": 3}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert survey.by_itself > 0


@pytest.mark.req("L24.reproof.explorer", "L05.explorer")
@pytest.mark.parametrize(
    "budget",
    [
        *(pytest.param({"pause": 1, move: 1, "continue": 1, "total": 3}, id=move) for move in SETUP_MOVES),
        pytest.param({"pause": 1, "ppt": 1, "kernel": 1, "continue": 1, "total": 4}, id="ppt and a kernel"),
        pytest.param({"pause": 1, "topology": 1, "scalar": 1, "continue": 1, "total": 4}, id="layout and scalar"),
        pytest.param({"ppt": 1, "validate": 1, "continue": 1, "total": 3}, id="ppt under a validation"),
    ],
)
def test_every_future_continued_on_a_moved_fact_completes_only_on_proof_the_fact_leaves_standing(budget):
    survey = explore(tiny(1, [-3], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert survey.taken["continue"] > 0


@pytest.mark.req("KERNEL.explorer")
def test_every_future_of_a_session_carried_onto_two_fresh_kernels_reaches_a_rest():
    survey = explore(tiny(2, [-3, -2], 2), {"kernel": 2, "pause": 2, "total": 4}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert survey.by_itself > 0


def test_no_future_resumes_round_a_power_state_changed_while_the_session_was_away():
    budget = {"profile": 2, "pause": 2, "crash": 1, "abort": 1, "close": 1, "total": 2}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("KC.8")
def test_no_future_resumes_over_a_co_another_tool_wrote_while_the_session_was_paused():
    budget = {"outside": 2, "pause": 2, "crash": 1, "dbfail": 1, "total": 2}
    survey = explore(tiny(2, [-3, -2], 2), budget, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


def survived_a_walk_value(fake: Fake) -> bool:
    return any(value for _, values in fake.proven_newest_first() for value in values)


def at_the_first_test(fake: Fake) -> bool:
    return fake.worker is not None


@pytest.mark.req("L18.b.quarantine", "L18.d.8.reengage", "L18.d.8.reengage.proof", "L05.explorer")
@pytest.mark.parametrize(
    ("until", "said"),
    [(survived_a_walk_value, "(backed off from "), (at_the_first_test, " from stock")],
    ids=["a walk value only survived", "nothing survived"],
)
def test_every_future_of_a_quarantined_session_re_engaged_on_proven_ground_reaches_a_rest(until, said):
    fake = tiny(2, [-6, -4], 2, max_offset=-6, starts=((0, -5), (1, -5)))
    while not until(fake):
        assert fake.progress()
    for _ in range(QUARANTINE_STREAK):
        while fake.worker is None:
            assert fake.progress()
        act(fake, "crash")
        act(fake, "resume")
    assert fake.state.lifecycle is Lifecycle.QUARANTINED
    probe = clone(fake)
    act(probe, "reengage")
    assert any(line.startswith("reengaged: ") and said in line for line in probe.log)
    survey = explore(fake, {"crash": 1, "reengage": 1, "press": 1, "total": 2}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert survey.taken["reengage"] > 0
    assert "completed" in survey.leaves


@pytest.mark.req("D20", "L04.a.hint")
def test_every_future_of_a_session_started_from_a_completed_sessions_values_reaches_a_rest():
    earlier = tiny(2, [-2, -3], 2)
    run_to_rest(earlier, 10_000)
    fake = tiny(2, [-3, -1], 2, completed=(earlier.db,))
    assert [(r.core, r.start) for r in fake.state.cores] == [(0, -2), (1, -3)]
    unfaulted = clone(fake)
    run_to_rest(unfaulted, 10_000)
    assert (1, -3) in unfaulted.failed_at
    assert [(r.core, r.value, r.start) for r in unfaulted.db.cores] == [(0, -3, -2), (1, -1, 0)]
    survey = explore(fake, {**ONE_OF_EACH, "total": 1}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


@pytest.mark.req("PROGRAM_FAULT.explorer")
def test_no_transition_of_any_future_reads_the_program_faults_a_report_carries():
    survey = explore(tiny(2, [-3, -2], 2), {"program_fault": 2, "crash": 1, "pause": 1, "total": 3}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves
    assert survey.taken["program_fault"] > 0


@pytest.mark.req("ENTRY_READS.3", "U27")
def test_an_outside_write_while_running_is_caught_before_the_next_test():
    survey = explore(tiny(2, [-3, -2], 2), {"outside": 2, "pause": 1, "total": 2}, cap=2_000_000)
    assert set(survey.leaves) <= AT_REST
    assert "completed" in survey.leaves


def test_the_walk_offers_an_outside_write_to_a_paused_session_only_while_a_resume_is_left():
    fake = tiny(3, [-4, 0, -2], 2)
    budget = {"crash": 2, "dbfail": 1, "profile": 2, "setup": 2, "outside": 1, "total": 3}
    for move in ("profile", "fire", "resume", "crash", "resume", "resume"):
        offered = dict(moves(fake, budget))
        assert move in offered, f"the walk does not offer {move} here, only {sorted(offered)}"
        act(fake, move)
        budget = offered[move]
    assert (fake.state.pause.reason, budget.get("resume", USER_RESUMES)) == (PauseReason.SETUP_CHANGED, 0)
    assert "outside" not in dict(moves(fake, budget))


@pytest.mark.slow
def test_every_future_with_a_deeper_fault_budget():
    total = int(os.environ.get("TUNER_FUTURES_FAULTS", "3"))
    cap = int(os.environ.get("TUNER_FUTURES_CAP", "5000000"))
    survey = explore(
        tiny(3, [-4, 0, -2], 2),
        {**ONE_OF_EACH, "crash": 2, "profile": 2, "setup": 2, "outside": 1, "total": total},
        cap=cap,
    )
    print(f"\nreachable states {survey.states}, leaves {survey.leaves}")
    assert set(survey.leaves) <= AT_REST


@st.composite
def worlds(draw):
    cores = draw(st.integers(1, 6))
    domains = draw(st.integers(1, min(3, cores)))
    max_offset = draw(st.integers(-20, -3))
    edges = draw(st.lists(st.integers(max_offset, 0), min_size=cores, max_size=cores))
    smt = draw(st.booleans())
    method = draw(st.sampled_from(list(Method)))
    fake = fresh(
        cores,
        edges,
        domains,
        smt,
        max_offset=max_offset,
        k_1t=draw(st.integers(1, 4)),
        method=method,
        wait_between_cores_s=draw(st.sampled_from([0.0, 15.0])),
        safety_margin=draw(st.integers(0, 5)),
    )
    if order_problem(method, fake.config.selected, dict(fake.layout.domain_of)) is not None:
        fake = fresh(cores, edges, domains, smt, max_offset=max_offset, k_1t=2)
    return fake


@settings(
    max_examples=int(os.environ.get("TUNER_FUZZ_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@pytest.mark.req("L05.g", "L18.d.5")
@given(worlds(), st.lists(st.sampled_from(("deliver", "fire", "resume", *FAULTS)), max_size=80))
def test_a_random_future_never_breaks_a_rule_and_always_comes_to_rest(fake, script):
    start(fake)
    for move in script:
        options = {name for name, _ in moves(fake, {**ONE_OF_EACH, "total": 1})}
        if move in options:
            act(fake, move)
    fake.faults.refuse_writes = 0
    fake.faults.fail_commits = 0
    fake.temperature = 60.0
    for _ in range(20_000):
        options = moves(fake, {"total": 0})
        if not options:
            break
        act(fake, options[0][0])
    else:
        raise Broken("a random future did not come to rest within 20000 moves")
    assert settled(fake), f"rest in {fake.state.lifecycle} {fake.state.pause}"

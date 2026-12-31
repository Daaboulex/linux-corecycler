from __future__ import annotations

import contextlib
from collections import deque
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import TYPE_CHECKING

from corecycler.history.db import JournalRow
from corecycler.smu.driver import SHAPER_BAND_NAMES
from corecycler.tuner.held import at_end, may_hold, unproven
from corecycler.tuner.machine.resume import expected_on
from corecycler.tuner.machine.session import (
    ALLCORE_LOADS,
    HELD,
    NOT_WRITTEN,
    RECORDED_ONLY,
    co_problem,
    grade,
    left_by_a_sleep,
    reconstruct,
    transition,
)
from corecycler.tuner.machine.types import (
    HELD_STATUSES,
    Abort,
    Announce,
    AwaitWorker,
    CancelSchedule,
    Close,
    CloseDb,
    Commit,
    CoNotHeld,
    ContinuationDue,
    ContinueOnSetup,
    CrashEvidenceRead,
    DatabaseFailed,
    EndUnjudged,
    Evidence,
    FailContext,
    ForgetResident,
    Group,
    InFlight,
    InternalError,
    KernelLogRead,
    Klass,
    Lifecycle,
    Load,
    MachineConfig,
    MarkSurvived,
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
    Supersede,
    TestSpec,
    Transition,
    ValidateProfile,
    Waiting,
    WorkerReported,
    World,
    WriteCO,
    WriteShaper,
    WriteStockMarker,
)
from corecycler.tuner.wording import UNREADABLE, table_words

if TYPE_CHECKING:
    from collections.abc import Callable


class Died(BaseException):
    """The machine went down before the state a step had decided was stored."""


class Broken(AssertionError):
    pass


def replay_of(spec, epoch: int) -> tuple:
    return (spec.vector, spec.load, spec.seconds, spec.plan_seed, epoch)


def remembered(spec) -> bool:
    """An all-core load or a Bisect slot, whose failure the session keeps; a LIVE1-begun slot runs one core's load."""
    return spec.load in ALLCORE_LOADS or spec.stage is Stage.BISECT


def held(state: SessionState | Stored) -> tuple[tuple[int, int], ...]:
    return tuple((r.core, r.value) for r in state.cores)


def final_values(state: SessionState | Stored) -> dict[int, int]:
    """What a finished session leaves on its cores: the values that passed, each milder by the safety margin."""
    return {core: min(0, value + state.config.safety_margin) for core, value in held(state)}


def at_baseline_between_slots(st: Stored | None, co: dict[int, int]) -> bool:
    flow = None if st is None else st.flow
    return (
        flow is not None
        and flow.stage is Stage.BISECT
        and not any(r.in_test for r in st.cores)
        and all(co.get(core) == base for core, base in st.baseline)
    )


def table(max_at_50: int) -> tuple:
    return tuple((name, (0, max_at_50, 0) if name == "Max" else (0, 0, 0)) for name in SHAPER_BAND_NAMES)


def max_at_50(bands: tuple) -> int:
    return dict(bands).get("Max", (0, 0, 0))[1]


def base_of(bands: tuple) -> tuple:
    return tuple((name, (0, 0, 0)) for name, _ in bands)


SHAPER = "curve_shaper"
SHAPER_ZERO = table_words(table(0))
SHAPER_SET = "Min 0/0/0, Low -3/-2/-1, Medium 0/0/0, High 0/0/0, Max 0/0/0"
UNSEEN = frozenset({"app", "kernel", "ryzen_smu"})
UNSEEN_BY = {
    Klass.T1: UNSEEN | {"memory_clocks", "topology", "pbo ppt", "pbo tdc", "pbo edc"},
    Klass.T2: UNSEEN | {"memory_clocks", "pbo ppt", "pbo tdc", "pbo edc"},
}


def ground(setup: tuple[tuple[str, str], ...], unseen: frozenset[str]) -> tuple:
    """The setup a proof stands on: every verdict fact, and every part of the PBO fact, but those it does not see."""
    kept = []
    for name, value in setup:
        if name in RECORDED_ONLY or name in unseen:
            continue
        words = value.split() if name == "pbo" else []
        parts = tuple(part for part in zip(words[::2], words[1::2], strict=False) if f"pbo {part[0]}" not in unseen)
        kept.append((name, parts if name == "pbo" else value))
    return tuple(kept)


def whole_ground(s: SessionState) -> tuple:
    """What an all-core proof stands on: the setup, and the Curve Shaper table the session wrote with its values."""
    return ground(s.setup, UNSEEN), s.shaper


@dataclass(frozen=True, slots=True)
class Layout:
    cpus_of: tuple[tuple[int, tuple[int, ...]], ...]
    domain_of: tuple[tuple[int, int | None], ...]

    @staticmethod
    def make(cores: int, domains: int = 1, smt: bool = True) -> Layout:
        per = max(1, -(-cores // domains))
        cpus = tuple((c, (2 * c, 2 * c + 1) if smt else (c,)) for c in range(cores))
        return Layout(cpus, tuple((c, c // per) for c in range(cores)))


def kept_rows(rows: tuple[JournalRow, ...]) -> tuple[JournalRow, ...]:
    last: dict[int, JournalRow] = {}
    landed: dict[int, JournalRow] = {}
    for row in rows:
        last[row.core_id] = row
        if row.confirmed:
            landed[row.core_id] = row
    keep = {row.id for row in (*last.values(), *landed.values())}
    return tuple(row for row in rows if row.id in keep)


@dataclass
class Faults:
    refuse_writes: int = 0
    refuse_tables: int = 0
    fail_commits: int = 0
    slow_stops: int = 0
    fail_reads: int = 0
    dies_at_commit: bool = False
    dies_after_commit: bool = False


@dataclass(frozen=True, slots=True)
class Struck:
    software: frozenset[str] = frozenset()
    first: frozenset[tuple[str, tuple[tuple[int, int], ...]]] = frozenset()


def unstruck(state: SessionState) -> SessionState:
    return replace(state, strikes=(), software=(), resume_streak=0)


RESUME_READ_MOVES = (
    "state",
    "handling",
    "gap_at_event",
    "gap_grew",
    "behind",
    "store_failed_last",
    "stood",
    "unread",
    "dead_suspects",
    "dead_journal",
    "dead_away",
    "dead_co",
    "crash_note",
    "logged",
    "logged_theirs",
    "booted_unstored",
    "struck",
)


@dataclass
class Fake:
    layout: Layout
    edges: dict[int, int]
    bios: dict[int, int]
    state: SessionState = field(default_factory=SessionState)
    co: dict[int, int] = field(default_factory=dict)
    resident: dict[int, int | None] = field(default_factory=dict)
    db: Stored | None = None
    worker: InFlight | None = None
    stopped: InFlight | None = None
    last_report: Report | None = None
    timer: tuple[int, float] | None = None
    now: float = 0.0
    temperature: float | None = 60.0
    power: tuple[tuple[str, str], ...] = (("platform profile", "balanced"),)
    setup: tuple[tuple[str, str], ...] = (("bios", "A"),)
    tjmax_c: float | None = None
    co_range: tuple[int, int] | None = (-50, 10)
    gap_grew: bool = False
    boot: int = 0
    stored_boot: int = 0
    faults: Faults = field(default_factory=Faults)
    config: MachineConfig | None = None
    marker: tuple[int, int] | None = None
    behind: set[tuple[int, int]] = field(default_factory=set)
    stock_fail_owed: set[int] = field(default_factory=set)
    handling: str = ""
    failed_at: set[tuple[int, int]] = field(default_factory=set)
    failed_allcore: set[tuple] = field(default_factory=set)
    replayed_once: set[tuple] = field(default_factory=set)
    failed_vectors: set[tuple[tuple[int, int], ...]] = field(default_factory=set)
    failed_twice: set[tuple[tuple[int, int], ...]] = field(default_factory=set)
    failed_slots: set[tuple[tuple[int, int], ...]] = field(default_factory=set)
    log: list[str] = field(default_factory=list)
    edges_2t: dict[int, int] | None = None
    stacks: tuple[tuple[tuple[int, ...], tuple[int, ...], int], ...] = ()
    two_t_problem: str | None = None
    edges_hot: dict[int, int] | None = None
    edges_transient: dict[int, int] | None = None
    names_cores: bool = False
    edges_memory: dict[int, int] | None = None
    edges_endurance: dict[int, int] | None = None
    memory_skip: str = ""
    crash_note: tuple[tuple[Evidence, ...], bool] = ((), False)
    journal: tuple[JournalRow, ...] = ()
    journal_seq: int = 0
    dead_suspects: tuple[tuple[int, int], ...] = ()
    dead_journal: tuple[JournalRow, ...] = ()
    dead_away: tuple[tuple[int, int], ...] = ()
    booted: dict[int, int] = field(default_factory=dict)
    booted_unstored: dict[int, int] = field(default_factory=dict)
    wrote_in_boot: set[int] = field(default_factory=set)
    proven: dict[int, tuple[int, ...]] = field(default_factory=dict)
    superseded: dict[int, Stored] = field(default_factory=dict)
    outside: set[int] = field(default_factory=set)
    gap_at_event: bool = False
    stood: dict[int, int | None] = field(default_factory=dict)
    marked_cores: tuple[int, ...] = ()
    failure_due: bool = False
    flight: tuple[TestSpec, Report | None] | None = None
    opened: int | None = None
    store_failed_last: bool = False
    marked_no_failure: bool = False
    marker_kept: bool = False
    completed: tuple[Stored, ...] = ()
    crashed_bisect: bool = False
    owed: set[Stage | None] = field(default_factory=set)
    died_between_slots: bool = False
    epoch: int = 0
    unread: set[int] = field(default_factory=set)
    lies: tuple[str, ...] = ()
    dead_co: dict[int, int] = field(default_factory=dict)
    then: str | None = None
    boot_resume_due: bool = False
    clean_ends: frozenset[int] = frozenset()
    cools: bool = True
    logged: tuple[tuple[int, Evidence], ...] = ()
    logged_theirs: tuple[tuple[int, Evidence], ...] = ()
    slept: bool = False
    lingering: InFlight | None = None
    shaper_written: tuple | None = None
    shaper_outside: bool = False
    split_max: int = -1
    proofs: frozenset[int] = frozenset()
    passes: dict[tuple, int] = field(default_factory=dict)
    hot: frozenset[tuple] = frozenset()
    windows: frozenset[tuple] = frozenset()
    transient_run: dict[tuple, float] = field(default_factory=dict)
    struck: Struck = Struck()
    struck_stored: Struck = Struck()

    def __post_init__(self) -> None:
        if not self.co:
            self.co = dict(self.bios)

    def reads(self) -> tuple[tuple[str, str], ...]:
        written = None if self.shaper_written is None else table_words(self.shaper_written)
        return tuple((name, written if name == SHAPER and written else value) for name, value in self.setup)

    def shaper_now(self) -> str | None:
        return dict(self.reads()).get(SHAPER)

    def max_point(self) -> int:
        return 0 if self.shaper_written is None else max_at_50(self.shaper_written)

    def expects(self, state: SessionState) -> tuple[tuple[str, str], ...]:
        if not state.shaper or state.lifecycle not in (Lifecycle.RUNNING, Lifecycle.PAUSING):
            return state.setup
        return tuple((name, table_words(state.shaper) if name == SHAPER else value) for name, value in state.setup)

    def split(self) -> Split | None:
        if self.db is None:
            return None
        co = held(self.db)
        limits = tuple((core, value + self.split_max) for core, value in co)
        cores = tuple(core for core, _ in co)
        return Split(co, limits, (), (), table(self.split_max), cores, -self.split_max)

    def world(self) -> World:
        return World(
            bios_co=tuple(sorted(self.bios.items())),
            resident=tuple(sorted(self.resident.items())),
            stood=tuple(sorted(self.stood.items())),
            gap_grew=self.gap_grew or self.slept,
            power=self.power,
            setup=self.reads(),
            tjmax_c=self.tjmax_c,
            co_range=self.co_range,
            co_now=tuple(sorted(self.co.items())),
            now=self.now,
            temperature_c=self.temperature,
            stored=self.db,
            cpus_of=self.layout.cpus_of,
            domain_of=self.layout.domain_of,
            two_t_problem=self.two_t_problem,
            held_session=(self.db.session_id, self.db.status)
            if self.db is not None and self.db.status in HELD_STATUSES
            else None,
            proven=self.proven_newest_first() if self.db is not None and self.db.status == "quarantined" else (),
            completed=self.completed,
            newest=self.db,
            split=self.split(),
            outside=self.theirs(),
        )

    def proven_newest_first(self) -> tuple[tuple[int, tuple[int, ...]], ...]:
        return tuple((core, values) for core, values in sorted(self.proven.items()) if values)

    def survived(self, core: int, value: int) -> None:
        self.proven = {**self.proven, core: (value, *(v for v in self.proven.get(core, ()) if v != value))}

    def asked_from(self) -> dict[str, object]:
        return {
            name: type(value)(value) if isinstance(value, dict | set | list) else value
            for name, value in vars(self).items()
            if name != "log"
        }

    def unresumed(self, asked: dict[str, object]) -> None:
        moved = [name for name, was in asked.items() if name not in RESUME_READ_MOVES and getattr(self, name) != was]
        if moved:
            raise Broken(f"a resume whose read or store failed had already moved {', '.join(moved)}")
        for name in RESUME_READ_MOVES:
            setattr(self, name, asked[name])

    def post(self, event) -> str | None:
        queue = deque([event])
        lies, self.lies = self.lies, ()
        asked = self.asked_from() if isinstance(event, Resume) else None
        refused = None
        while queue:
            ev = queue.popleft()
            before = self.state
            theirs = set(self.outside)
            world = self.world()
            if isinstance(ev, Start | StartBoth | ContinueOnSetup | RestartOnSetup | ValidateProfile):
                world = replace(world, bios_co=tuple((core, self.co.get(core)) for core, _ in self.layout.cpus_of))
            if isinstance(ev, Resume | ValidateProfile) and ev.session_id in self.superseded:
                world = replace(world, stored=self.superseded[ev.session_id], proven=())
            if lies:
                world, ev = told(world, lies, self), told(ev, lies, self)
            try:
                result = transition(before, ev, world)
            except Exception as exc:
                raise Broken(f"transition raised on {type(ev).__name__} from {before.lifecycle}: {exc!r}") from exc
            self.gap_at_event = self.gap_grew
            self.gap_grew = False
            self.handling = type(ev).__name__
            resumed = isinstance(ev, CrashEvidenceRead) and result.state.lifecycle is Lifecycle.RUNNING
            if resumed and self.outside and not ev.asked.take_back:
                raise Broken(f"resumed over an outside write on cores {sorted(self.outside)}")
            went_on = isinstance(ev, ContinueOnSetup) and result.state.lifecycle is Lifecycle.RUNNING
            if went_on and self.outside and not ev.acknowledged:
                raise Broken(f"continued unasked over an outside write on cores {sorted(self.outside)}")
            validated = isinstance(ev, ValidateProfile) and result.state.lifecycle is Lifecycle.RUNNING
            if validated and self.outside and not ev.acknowledged:
                raise Broken(f"validated unasked over an outside write on cores {sorted(self.outside)}")
            went_on = went_on or validated
            taken = {}
            if resumed or went_on or (isinstance(ev, Start | StartBoth | RestartOnSetup) and result.refused is None):
                taken, self.outside = {core: self.co[core] for core in self.outside}, set()
            if isinstance(ev, CrashEvidenceRead):
                self.dead_co = {}
            refused = result.refused or refused
            stored_before = self.db
            if isinstance(ev, Resume) and result.state is not before:
                raise Broken("a resume moved the session before the last boot was read")
            stores_first = isinstance(ev, CrashEvidenceRead) and not ev.asked.abort
            if stores_first and not isinstance(result.effects[0], Commit | Supersede):
                raise Broken(f"a resume ran {type(result.effects[0]).__name__} before its store")
            held_here = before.lifecycle is Lifecycle.PAUSED and before.pause.reason is not PauseReason.DATABASE
            read_back = isinstance(ev, CrashEvidenceRead) and not held_here
            stood = reconstruct(stored_before) if read_back else before
            if isinstance(ev, CrashEvidenceRead) and ev.in_flight is not None and ev.in_flight[1] is not None:
                self.suspected(*ev.in_flight, result.state)
            follow = self.run(before, result)
            if follow is not None:
                self.outside |= {core for core, value in taken.items() if self.co[core] == value}
            self.state = result.state
            unstored = isinstance(follow, DatabaseFailed) and follow.unstored
            unread = isinstance(ev, Resume) and not ev.abort and isinstance(follow, DatabaseFailed)
            if unread or (stores_first and unstored):
                self.unresumed(asked)
                return f"session {event.session_id} is not resumed, nothing was changed: {follow.error}"
            if isinstance(follow, DatabaseFailed) and follow.unstored and self.state.lifecycle is Lifecycle.COMPLETED:
                self.state = before
                queue.append(follow)
                continue
            self.check_proof(ev, result.state)
            if result.state.flow is not None and result.state.flow.bisect is None:
                self.crashed_bisect = False
            if not isinstance(ev, Resume):
                self.check(stood, ev, result)
            self.check_ruled_out(ev, stood, result.state, theirs)
            self.check_theirs(ev, before, result, world)
            self.check_validation(stood, ev, result.state)
            if follow is None:
                self.check_settled(before, ev, result)
            in_row = ev.in_flight[1] if isinstance(ev, CrashEvidenceRead) and ev.in_flight is not None else None
            recorded = isinstance(ev, CrashEvidenceRead) and (ev.evidence or (in_row is not None and in_row.evidence))
            if isinstance(ev, CrashEvidenceRead) and ev.stale_db and ev.no_failure and not recorded:
                self.check_unmoved(stored_before, result.state, "a test that failed nothing, lost with the database,")
            if isinstance(ev, CrashEvidenceRead) and ev.dirty_end and stored_before is not None:
                after = result.state
                if self.died_between_slots:
                    self.died_between_slots = False
                    self.check_unmoved(
                        stored_before,
                        after,
                        "a dead boot between two bisection slots, every owned core at its baseline,",
                    )
                counts = (
                    ("incidents", len(after.incidents), len(stored_before.incidents)),
                    ("resume_streak", after.resume_streak, stored_before.resume_streak),
                )
                for name, now, before_boot in counts:
                    if now > before_boot + 1:
                        raise Broken(f"one dead boot raised {name} by more than one: it was attributed twice")
                if (
                    ev.was_running
                    and after.lifecycle is Lifecycle.RUNNING
                    and len(after.incidents) <= len(stored_before.incidents)
                    and after.resume_streak <= stored_before.resume_streak
                ):
                    raise Broken("a crash raised neither the incidents nor the resume streak, so it can repeat forever")
            if follow is not None:
                queue.append(follow)
            elif self.stopped is not None:
                stopped, self.stopped = self.stopped, None
                queue.append(self.ended(stopped, cut=True))
        return refused

    def theirs(self) -> tuple[tuple[int, int, int], ...]:
        return tuple(
            (core, self.resident.get(core, self.stood.get(core)), self.co[core])
            for core, _ in self.state.baseline
            if self.written_by_another(self.state, core)
        )

    def written_by_another(self, state: SessionState, core: int) -> bool:
        wrote, reads = self.resident.get(core, self.stood.get(core)), self.co.get(core)
        if wrote is None or reads is None or reads == wrote:
            return False
        return not ((self.gap_at_event or self.slept) and left_by_a_sleep(state, core, reads))

    def new_process(self) -> None:
        self.state = SessionState()
        self.struck = self.struck_stored
        self.resident = {}
        self.stood = {}
        self.slept = False
        self.worker = None
        self.stopped = None
        self.timer = None
        self.last_report = None
        self.unread = set()
        self.then = None
        self.lingering = None
        self.booted_unstored = {}

    def read_away(self) -> tuple[tuple[int, int], ...]:
        """The cores this process read with another program's value and paused for, each with that value: what the
        rig's CO reads show of a boot that ends here."""
        pause = self.state.pause
        if pause is None or pause.reason is not PauseReason.OUTSIDE_WRITE:
            return ()
        return tuple(sorted((core, self.co[core]) for core in pause.cores if core in self.outside))

    def reboot(self) -> None:
        away = self.read_away()
        self.new_process()
        self.clean_ends = self.clean_ends | {self.boot}
        self.dead_away = away
        self.dead_journal = self.journal
        self.journal = ()
        self.boot += 1
        self.co = dict(self.bios)
        self.booted, self.booted_unstored, self.wrote_in_boot = {}, {}, set()
        self.resident = {}
        self.outside = set()
        self.shaper_written = None
        self.shaper_outside = False
        self.boot_resume_due = True

    def abort_unread(self) -> None:
        session = self.db.session_id
        rows = [row for row in self.journal if row.session_id == session]
        taken = bool(rows) and any(
            row.session_id != session and row.id > max(own.id for own in rows) for row in self.journal
        )
        for core in () if taken else sorted({row.core_id for row in rows}):
            self.co[core] = 0
            self.resident[core] = 0
        self.db = replace(self.db, status="aborted")
        if self.marker is not None and self.marker[1] == session:
            self.marker = None

    def run(self, before: SessionState, result: Transition):
        acting = result.state if result.state.session_id is not None else before
        tightened = None
        for effect in result.effects:
            if isinstance(effect, WriteCO) and self.resident.get(effect.core) is not None:
                if effect.value < self.resident[effect.core]:
                    tightened = effect.core
                elif effect.value > self.resident[effect.core] and tightened is not None:
                    raise Broken(f"core {effect.core} loosened after core {tightened} tightened in one vector change")
            follow = self.apply(acting, effect)
            if follow is not None:
                return follow
        return None

    def owned(self, state: SessionState) -> dict[int, int]:
        return dict(state.baseline) if state.baseline else {}

    def check_shaper_owner(self, state: SessionState, bands: tuple, allowed: tuple) -> None:
        if set(self.owned(state)) != {core for core, _ in self.layout.cpus_of}:
            raise Broken(f"session {state.session_id} wrote the Curve Shaper without owning every core")
        if bands not in allowed:
            raise Broken(f"session {state.session_id} wrote the Curve Shaper {bands}, neither its table nor 0")

    def apply(self, state: SessionState, effect):
        cfg = state.config
        match effect:
            case WriteCO(core=core, value=value):
                if core not in self.owned(state):
                    raise Broken(f"wrote core {core}, which the session does not own")
                if cfg is not None and not cfg.max_offset <= value <= 0:
                    raise Broken(f"wrote {value} to core {core}, outside [{cfg.max_offset}, 0]")
                if core in self.outside:
                    raise Broken(f"wrote {value} to core {core} over another program's {self.co[core]}, unasked")
                if self.faults.refuse_writes > 0:
                    self.faults.refuse_writes -= 1
                    self.resident[core] = None
                    self.journaled(state.session_id, core, value, confirmed=False)
                    return SmuRefused(core, value, "injected refusal")
                self.co[core] = value
                self.resident[core] = value
                self.outside.discard(core)
                self.journaled(state.session_id, core, value, confirmed=True)
            case WriteShaper(bands=bands):
                self.check_shaper_owner(state, bands, (state.shaper,))
                if self.faults.refuse_tables > 0:
                    self.faults.refuse_tables -= 1
                    self.shaper_outside = False
                    return ShaperRefused("injected refusal")
                self.shaper_written, self.shaper_outside = bands, False
            case RevertAll(values=values, journal=journal, asked=asked, shaper=shaper):
                if journal and self.handling == "DatabaseFailed":
                    raise Broken("the database-failure handler journaled its revert into the failed database")
                for core, value in values:
                    if core not in self.owned(state):
                        raise Broken(f"reverted core {core}, which the session does not own")
                    if self.written_by_another(state, core) and not asked:
                        continue
                    known = self.resident.get(core, self.stood.get(core)) is not None
                    if core in self.outside and known and not asked:
                        raise Broken(f"put core {core} back over another program's {self.co[core]}, unasked")
                    self.co[core] = value
                    self.resident[core] = value
                    self.outside.discard(core)
                    if journal:
                        self.journaled(state.session_id, core, value, confirmed=True)
                if shaper:
                    self.check_shaper_owner(state, shaper, (state.shaper, base_of(state.shaper)))
                    if asked or not self.shaper_outside:
                        self.shaper_written, self.shaper_outside = shaper, False
            case StopWorker(token=token):
                if self.worker is not None and self.worker.token == token and self.faults.slow_stops > 0:
                    self.faults.slow_stops -= 1
                    self.lingering = self.worker
                    self.worker = None
                elif self.worker is not None and self.worker.token == token:
                    cut = None if state.pause is None else state.pause.cut
                    self.stopped = self.worker if cut == self.worker else None
                    self.worker = None
            case AwaitWorker():
                pass
            case Commit() | Supersede() if self.faults.dies_at_commit:
                raise Died
            case Commit(stored=st, first=first, parent=parent, opens=opens):
                if self.faults.fail_commits > 0:
                    self.faults.fail_commits -= 1
                    if not first:
                        self.behind.add((st.session_id, self.boot))
                    self.store_failed_last = True
                    return DatabaseFailed("injected database failure", first, unstored=True)
                if self.db is not None and st.session_id == self.db.session_id:
                    self.check_bounds_only_tighten(self.db, st)
                    if self.db.status == "quarantined" and st.status in HELD_STATUSES:
                        self.epoch += 1
                self.landed(st.session_id)
                self.failure_due = False
                if opens is not None:
                    self.flight = (opens[1], None)
                elif not any(r.in_test for r in st.cores):
                    self.flight = None
                if first:
                    self.journal = ()
                    self.booted = {core: value for core, value in st.base_co if value is not None}
                    self.booted_unstored = {}
                    self.forget_session(proofs=parent is None)
                self.booted = {**self.booted_unstored, **self.booted}
                self.booted_unstored = {}
                self.db = st
                stock_unstable = state.pause is not None and state.pause.reason is PauseReason.STOCK_UNSTABLE
                if stock_unstable or (st.status == "aborted" and self.store_failed_last):
                    self.stock_fail_owed.clear()
                self.store_failed_last = False
                self.struck_stored = self.struck
                if st.status == "completed":
                    self.completed = (*(c for c in self.completed if c.session_id != st.session_id), st)
                self.retract(st)
                self.stored_boot = self.boot
                self.opened = None if opens is None else opens[0]
                if self.faults.dies_after_commit:
                    raise Died
            case EndUnjudged(session_id=session):
                if self.faults.fail_commits > 0:
                    self.faults.fail_commits -= 1
                    return DatabaseFailed("injected database failure", unstored=True)
                if not self.marker_kept:
                    self.landed(session)
                for core, _ in state.baseline if self.marker_kept else ():
                    if not self.written_by_another(state, core):
                        self.journaled(session, core, 0, confirmed=True)
                self.db = replace(self.db, status="aborted")
            case Supersede(parent=parent, child=child, origin=origin):
                if self.faults.fail_commits > 0:
                    self.faults.fail_commits -= 1
                    return DatabaseFailed("injected database failure", unstored=True)
                if self.db is None or parent.session_id != self.db.session_id or parent.status != "superseded":
                    raise Broken(f"superseded {parent.session_id} ({parent.status}), not the stored session")
                self.superseded = {**self.superseded, parent.session_id: parent}
                if parent.session_id in self.proofs:
                    self.proofs = self.proofs | {child.session_id}
                self.landed(parent.session_id, child.session_id)
                self.db = child
                self.journal = ()
                self.booted, self.booted_unstored = {}, {}
                if origin == "restart":
                    self.forget_session()
                else:
                    self.epoch += 1
                    self.proven = {core: (min(values),) for core, values in self.proven.items() if values}
                self.struck_stored = self.struck
                self.stored_boot = self.boot
            case StartWorker(token=token, spec=spec):
                if self.opened != token:
                    raise Broken(f"test {token} starts though its row was not stored with the state that holds it")
                reads = tuple((core, self.co.get(core)) for core, _ in self.layout.cpus_of)
                problem = co_problem(state, spec.vector, World(cpus_of=self.layout.cpus_of, co_now=reads))
                if problem is not None:
                    reason, detail, cores = problem
                    return CoNotHeld(token, reason, detail, cores, ())
                self.check_start(state, spec)
                self.slept = False
                self.worker = InFlight(token, spec)
            case Schedule(token=token, seconds=seconds):
                self.timer = (token, self.now + seconds)
            case CancelSchedule():
                self.timer = None
            case ForgetResident():
                self.stood.update(self.resident)
                self.resident = {}
            case MarkSurvived(exclude=exclude):
                rep = self.last_report
                proves = rep is not None and rep.group in (Group.PASS, Group.SILICON, Group.THERMAL)
                if not proves or rep.skipped or rep.unblamed_corrected:
                    raise Broken(f"values marked survived after a report that proves nothing: {rep}")
                self.mark_survived(set(exclude))
            case ReadCrashEvidence(asked=asked) if self.faults.fail_reads > 0:
                self.faults.fail_reads -= 1
                return DatabaseFailed("injected read failure", asked=asked)
            case ReadCrashEvidence(asked=asked):
                session = asked.session_id
                elsewhere = self.stored_boot != self.boot
                dirty = elsewhere and self.stored_boot not in self.clean_ends
                read = self.stored_boot if elsewhere else self.boot
                written = {row.core_id: row.value for row in self.journal if row.confirmed}
                if self.marker is not None and self.marker[0] == self.boot:
                    written.update(dict.fromkeys(self.marked_cores, 0))
                if not elsewhere:
                    self.unread.add(session)
                behind = (session, read) in self.behind or self.marked_no_failure
                if self.marker == (read, session) and not behind:
                    raise Broken(
                        f"session {session}'s resume read a lost verdict in boot {read}, where its stored state did "
                        "not fall behind or has been stored since"
                    )
                evidence, shared = self.crash_note if dirty else ((), False)
                dead = tuple(ev for boot, ev in self.logged if elsewhere and boot == read)
                this = tuple(ev for boot, ev in self.logged if boot == self.boot)
                evidence, self.logged = (*dead, *evidence, *this), ()
                not_ours = tuple(ev for boot, ev in self.logged_theirs if boot in (read, self.boot))
                self.logged_theirs = ()
                self.crash_note = ((), False)
                suspects = self.dead_suspects if dirty else ()
                self.dead_suspects = ()
                dead_rows = [row for row in self.dead_journal if row.session_id == session]
                away = self.dead_away if elsewhere else ()
                ends = {core: at_end(may, session).value for core, may in may_hold(dead_rows).items()}
                ends = {core: value for core, value in {**ends, **dict(away)}.items() if value is not None}
                died_at = tuple(sorted(ends.items())) if elsewhere else ()
                wrote_here = set(self.wrote_in_boot)
                wrote_here |= (
                    set(self.marked_cores) if self.marker is not None and self.marker[0] == self.boot else set()
                )
                for core, _ in self.layout.cpus_of:
                    if self.co.get(core) is not None and core not in wrote_here and core not in self.booted:
                        self.booted_unstored.setdefault(core, self.co[core])
                self.dead_journal = self.dead_away = ()
                booted = {**self.booted_unstored, **self.booted}
                if self.db is not None:
                    self.stood, self.resident = expected_on(self.db, booted, written, not elsewhere), {}
                return CrashEvidenceRead(
                    asked,
                    dirty_end=dirty,
                    same_boot=not elsewhere,
                    was_running=self.db is not None and self.db.status == "running",
                    stale_db=self.marker == (read, session),
                    no_failure=self.marked_no_failure and self.marker is not None and self.marker[1] == session,
                    shared_uncorrected=shared,
                    suspects=suspects,
                    died_at=died_at,
                    unowned_at_death=tuple(core for core, _ in away),
                    evidence=evidence,
                    co_now=tuple((core, self.co.get(core)) for core, _ in self.layout.cpus_of),
                    expected=tuple(sorted(self.stood.items())),
                    marked_now=self.marker == (self.boot, session),
                    in_flight=self.flight,
                    theirs=not_ours,
                    booted=tuple(sorted(booted.items())),
                )
            case WriteStockMarker(keep=keep):
                self.marker_kept = keep and self.marker is not None
                if self.marker_kept:
                    return None
                marked = self.marker is not None and self.marker[1] == state.session_id
                self.failure_due = self.failure_due or (marked and not self.marked_no_failure)
                self.marker = (self.boot, state.session_id)
                self.marked_cores = tuple(
                    core for core, _ in state.baseline if not self.written_by_another(state, core)
                )
                self.marked_no_failure = not self.failure_due
            case Announce(kind=kind, text=text):
                self.log.append(f"{kind}: {text}")
            case CloseDb():
                pass
            case _:
                raise Broken(f"unknown effect {effect!r}")
        return None

    def landed(self, *sessions: int) -> None:
        self.behind = {entry for entry in self.behind if entry[0] not in sessions}
        if self.marker is not None and self.marker[1] in sessions:
            if self.marker[0] == self.boot:
                for core in self.marked_cores:
                    self.journaled(self.marker[1], core, 0, confirmed=True)
            self.marker = None

    def forget_session(self, proofs: bool = True) -> None:
        self.proven = {}
        self.failed_at = set()
        self.failed_allcore = set()
        self.replayed_once = set()
        self.failed_vectors = set()
        self.failed_twice = set()
        self.failed_slots = set()
        self.stock_fail_owed = set()
        self.struck = self.struck_stored = Struck()
        if proofs:
            self.passes = {}
            self.hot = frozenset()
            self.windows = frozenset()
            self.transient_run = {}

    def check_bounds_only_tighten(self, old: Stored, new: Stored) -> None:
        olds = {r.core: r.fb for r in old.cores}
        for r in new.cores:
            before = olds.get(r.core)
            if before is not None and (r.fb is None or r.fb < before):
                raise Broken(f"core {r.core}'s fail bound loosened from {before} to {r.fb}")

    def check_start(self, state: SessionState, spec) -> None:
        if state.session_id in self.superseded:
            raise Broken(f"superseded session {state.session_id} ran a test")
        if spec.quick and self.crashed_bisect:
            raise Broken("a quick group ran after a dead boot inside a group of its bisection")
        if spec.stage is Stage.SOAK and state.flow.dirty:
            raise Broken("a SOAK test started on a dirty profile, which must be proven again first")
        verdict = [item for item in self.reads() if item[0] not in RECORDED_ONLY]
        if [item for item in self.expects(state) if item[0] not in RECORDED_ONLY] != verdict:
            raise Broken(f"a test started on the setup {self.reads()}, not the session's {self.expects(state)}")
        for core, value in spec.vector:
            fb = state.core(core).fb
            if value != 0 and fb is not None and value <= fb:
                raise Broken(f"core {core} runs at {value} in a {spec.stage} test, at or past its fail bound {fb}")
        rec = state.core(spec.core)
        if rec.fb is not None and spec.value <= rec.fb:
            raise Broken(f"core {spec.core} tested at {spec.value}, at or past its fail bound {rec.fb}")
        if spec.value == 0:
            if spec.core in self.stock_fail_owed:
                raise Broken(f"core {spec.core} retested at stock after a stock FAIL with no STOCK_UNSTABLE pause")
        elif (spec.core, spec.value) in self.failed_at or any(
            core == spec.core and value != 0 and spec.value < value for core, value in self.failed_at
        ):
            raise Broken(f"core {spec.core} tested at {spec.value} after a FAIL at or above it")
        vector = dict(spec.vector)
        if spec.stage is Stage.TIGHTEN:
            for failed in self.failed_vectors:
                moved = {core: value for core, value in failed if value != 0}
                if moved and all(vector[core] <= value for core, value in moved.items()):
                    raise Broken(f"a TIGHTEN test at {vector} is at or past {moved}, where an all-core test failed")
        if vector.get(spec.core) != spec.value:
            raise Broken(f"core {spec.core}'s test value {spec.value} is not its value in the test vector")
        if set(vector) != {core for core, _ in state.baseline}:
            raise Broken(f"the test vector {sorted(vector)} does not cover exactly the owned cores")
        for core, value in vector.items():
            if self.co.get(core) != value:
                raise Broken(f"core {core} sits at {self.co.get(core)} during a {spec.stage} test that needs {value}")

    def check_settled(self, before: SessionState, event, result: Transition) -> None:
        s = result.state
        if (
            isinstance(event, WorkerReported)
            and isinstance(before.slot, InFlight)
            and before.slot.token == event.token
            and (before.slot.spec.load in ALLCORE_LOADS or before.slot.spec.stage in (Stage.SEARCH, Stage.BISECT))
            and s.lifecycle is Lifecycle.RUNNING
            and isinstance(s.slot, Waiting)
        ):
            for core, base in s.baseline:
                if self.co.get(core) != base and core not in self.outside:
                    raise Broken(
                        f"core {core} waits at {self.co.get(core)} after a {before.slot.spec.stage} test "
                        f"reported {event.report.group}, not at its baseline {base}"
                    )

    def check_validation(self, before: SessionState, event, after: SessionState) -> None:
        """A validation owes a clean test at its values after a failure there: a stage's failure owes that stage's
        test, and a dead boot or a stock core's machine check owes the next test at those values, whatever stage it
        belongs to. While its cores hold those values it completes owing nothing, and an Abort ends aborted exactly
        while it owes something (D95, D101) or its values sit at or past a failure that still bars them (D118)."""
        if (
            isinstance(event, ValidateProfile | StartBoth)
            and after.flow is not None
            and after.flow.validating is not None
        ):
            self.owed = set()
            return
        flow = before.flow
        if flow is None or flow.validating is None or flow.carried or held(before) != flow.validating:
            return
        read = (
            isinstance(event, KernelLogRead) and isinstance(before.slot, Waiting) and before.slot.token == event.token
        )
        if read and any(ev.charged == 0 and ev.core in dict(flow.validating) for ev in event.evidence):
            self.owed.add(None)
        owing = sorted("the next test" if stage is None else stage.value for stage in self.owed)
        if after.lifecycle is Lifecycle.COMPLETED and owing:
            raise Broken(f"a validation completed at its values {dict(flow.validating)} owing a clean pass: {owing}")
        barred = self.barring(dict(flow.validating))
        proof = flow.split_of is not None
        if (
            isinstance(event, Abort)
            and after.lifecycle is Lifecycle.ABORTED
            and not owing
            and barred is None
            and not proof
        ):
            raise Broken(
                f"a validation aborted at its values {dict(flow.validating)} though a clean test at them followed "
                "every failure"
            )

    def check_proof(self, event, after: SessionState) -> None:
        if isinstance(event, StartBoth) and after.lifecycle is Lifecycle.RUNNING:
            self.proofs = self.proofs | {after.session_id}
        if after.lifecycle is not Lifecycle.COMPLETED or after.session_id not in self.proofs:
            return
        if isinstance(event, Abort):
            raise Broken(f"an abort completed session {after.session_id}, a Both session that never proved its split")
        self.proofs = self.proofs - {after.session_id}

    def check_unmoved(self, stored: Stored, after: SessionState, what: str) -> None:
        """A dead boot between two slots of a bisection, every owned core at its baseline when the boot died, is
        evidence about the baseline (L18.d.4.3b.between), and a test that did not fail is none against its values when
        the database lost its result (VERDICT.47): neither convicts a core nor moves a value or fail bound. A resume
        that carries on as a new session on a changed setup starts its values again, and still moves no fail bound
        and counts no crash."""
        carried_on = after.session_id != stored.session_id
        was = {r.core: (r.value, r.fb, r.crash_count) for r in stored.cores}
        for r in after.cores:
            if (was[r.core][0] if carried_on else r.value, r.fb, r.crash_count) != was[r.core]:
                raise Broken(
                    f"{what} moved core {r.core} from (value, fail bound, crashes) {was[r.core]} to "
                    f"{(r.value, r.fb, r.crash_count)}"
                )

    def judge_validation(self, spec, report: Report, cut: bool) -> None:
        flow = self.state.flow
        if flow is None or flow.validating is None:
            return
        stage = flow.bisect.entry if spec.stage is Stage.BISECT else spec.stage
        at_profile = spec.vector == flow.validating
        if cut:
            if at_profile and report.group is Group.SILICON and report.named and not report.evidence:
                self.owed.add(stage)
            return
        vector = dict(spec.vector)
        if held(self.state) == flow.validating and any(vector.get(ev.core) == 0 for ev in report.evidence):
            self.owed.add(None)
        if not at_profile:
            return
        lost = self.faults.fail_commits > 0
        if report.group is Group.SILICON or (report.group is Group.ENVIRONMENT and spec.load is Load.SOAK):
            self.owed.add(stage)
        elif report.group is Group.PASS and not report.evidence and not report.skipped and not lost:
            self.owed -= {stage, None}

    def check(self, before: SessionState, event, result: Transition) -> None:
        s = result.state
        if s.lifecycle is Lifecycle.PAUSED and s.pause.reason is PauseReason.RESUMING:
            raise Broken(f"{type(event).__name__} left the session as it was read back, neither going on nor paused")
        if s.lifecycle is Lifecycle.PAUSED:
            for core, base in s.baseline:
                if self.co.get(core) != base and core not in self.outside:
                    raise Broken(f"paused ({s.pause.reason}) with core {core} at {self.co.get(core)}, not {base}")
            if s.shaper and not self.shaper_outside and self.shaper_now() != table_words(base_of(s.shaper)):
                raise Broken(f"paused ({s.pause.reason}) with the Curve Shaper at {self.shaper_now()}, not 0")
        if s.lifecycle is Lifecycle.COMPLETED and isinstance(event, Abort) and self.moved_from(s):
            for core, base in s.baseline:
                if self.co.get(core) != base and core not in self.outside:
                    raise Broken(f"an abort on a moved setup left core {core} at {self.co.get(core)}, not {base}")
            if s.shaper and not self.shaper_outside and self.shaper_now() != table_words(base_of(s.shaper)):
                raise Broken(f"an abort on a moved setup left the Curve Shaper at {self.shaper_now()}, not 0")
        elif s.lifecycle is Lifecycle.COMPLETED:
            if s.shaper:
                if not self.shaper_outside and self.shaper_now() != table_words(s.shaper):
                    raise Broken(f"completed with the Curve Shaper at {self.shaper_now()}, not its table")
                past = [r.core for r in s.cores if r.value + max_at_50(s.shaper) < self.edges[r.core]]
                if past:
                    raise Broken(
                        f"completed with cores {past} past their true edge at their CO and the Shaper together"
                    )
            finals = {r.core: r.value for r in s.cores}
            self.check_proven(s)
            if self.stacked(finals):
                raise Broken(f"completed with values {finals} that fail together")
            endurance = self.edges_endurance if s.config.endurance else None
            for edges in (self.edges_hot, self.edges_transient, self.edges_memory, endurance):
                if edges is not None and any(finals[core] < edges[core] for core in finals):
                    raise Broken(f"completed with values {finals} that fail an all-core load")
            for vector, *_ in self.failed_allcore:
                failed = {core: value for core, value in vector if value != 0}
                if failed and all(finals[core] <= value for core, value in failed.items()):
                    raise Broken(f"completed with values {finals} at or past {dict(vector)}, a failed all-core vector")
            two_cpus = all(len(cpus) >= 2 for _, cpus in self.layout.cpus_of)
            for r in s.cores:
                edge = self.edges[r.core]
                if two_cpus and self.edges_2t is not None:
                    edge = max(edge, self.edges_2t[r.core])
                if r.value < edge:
                    raise Broken(f"completed with core {r.core} at {r.value}, past its true edge {edge}")
                if r.phase is not Phase.PROVEN:
                    raise Broken(f"completed with core {r.core} still {r.phase}")
                if r.fb is not None and r.value <= r.fb:
                    raise Broken(f"completed with core {r.core} at {r.value}, at or past its fail bound {r.fb}")
                failed = [value for core, value in self.failed_at if core == r.core and value != 0]
                if failed and r.value <= max(failed):
                    raise Broken(
                        f"completed with core {r.core} at {r.value}, at or past its failed test at {max(failed)}"
                    )
                final = final_values(s)[r.core]
                if self.co.get(r.core) != final:
                    raise Broken(f"completed but core {r.core} sits at {self.co.get(r.core)}, not {final}")

    def check_theirs(self, ev, before: SessionState, result: Transition, world: World) -> None:
        """A record at a value the tuner did not write fails nothing, and neither does one at stock or at no known
        moment on a core that held another program's value when its boot ended: the same read without them leaves
        every core where this one does. An uncorrected one after a crash is the crash, and the read then leaves every
        core where a crash at a core outside the session would. Each record at a value the tuner did not write on a
        core the session tunes is named as not judged wherever the read's records are judged at all."""
        if not isinstance(ev, CrashEvidenceRead | KernelLogRead):
            return
        held_by_another = set(ev.unowned_at_death) if isinstance(ev, CrashEvidenceRead) else set()
        own = tuple(r for r in ev.evidence if r.charged or r.core not in held_by_another)
        not_ours = (*ev.theirs, *(r for r in ev.evidence if r not in own))
        if not not_ours:
            return
        tuned = {r.core for r in (world.stored or before).cores}
        is_the_crash = isinstance(ev, CrashEvidenceRead) and ev.dirty_end and not all(r.corrected for r in not_ours)
        elsewhere = (Evidence(max(tuned) + 1, False, None),) if is_the_crash else ()
        without = transition(before, replace(ev, theirs=(), evidence=(*own, *elsewhere)), world).state
        after = result.state
        if without.session_id == after.session_id:
            twin = {r.core: r for r in without.cores}
            for r in after.cores:
                t = twin[r.core]
                if (r.value, r.fb, r.crash_count) != (t.value, t.fb, t.crash_count):
                    raise Broken(
                        f"a record at a value the tuner did not write moved core {r.core} to "
                        f"{(r.value, r.fb, r.crash_count)}, {(t.value, t.fb, t.crash_count)} without it"
                    )
        judged = isinstance(ev, KernelLogRead) and ev.problem is None and after is not before
        if isinstance(ev, CrashEvidenceRead):
            judged = not ev.other_session_wrote and (ev.same_boot or not ev.stale_db)
        named = [e for e in result.effects if isinstance(e, Announce) and e.text.endswith(NOT_WRITTEN)]
        unnamed = sum(r.core in tuned for r in ev.theirs)
        if judged and len(named) != unnamed:
            raise Broken(f"{unnamed} records at a value the tuner did not write, {len(named)} named")

    def check_ruled_out(self, ev, before: SessionState, after: SessionState, theirs: set[int]) -> None:
        """A value a read says failed a core is never open to it again: one a record is charged to, one on the core
        when the machine died with nothing else to explain it, and one the journal shows on a core the next boot names
        with an uncorrected record. A core read with another program's value when its boot ended fails no value by
        its end, and still fails the value a record of it is charged to."""
        if not isinstance(ev, CrashEvidenceRead | KernelLogRead):
            return
        waited = before.lifecycle is Lifecycle.RUNNING and isinstance(before.slot, Waiting)
        if isinstance(ev, KernelLogRead) and not (waited and before.slot.token == ev.token):
            return
        failed = [(record.core, record.charged) for record in ev.evidence if record.charged]
        if isinstance(ev, CrashEvidenceRead):
            if ev.other_session_wrote or (ev.stale_db and not ev.same_boot):
                return
            unexplained = ev.dirty_end and not ev.evidence and not ev.theirs and not ev.shared_uncorrected
            if unexplained and before.flow.stage is not Stage.BISECT:
                failed.extend(suspect for suspect in ev.suspects if suspect[0] not in ev.unowned_at_death)
            died = dict(ev.died_at)
            if ev.dirty_end and before.flow.stage is not Stage.BISECT:
                failed.extend(
                    (record.core, died[record.core])
                    for record in ev.evidence
                    if record.charged is None and record.core in died and record.core not in ev.unowned_at_death
                )
        bounds = {r.core: r.fb for r in after.cores if r.core not in theirs}
        for core, value in failed:
            if value and core in bounds and (bounds[core] is None or bounds[core] < value):
                raise Broken(f"{type(ev).__name__} left core {core} open to {value}, which it names as failed there")

    def moved_from(self, held: SessionState | Stored) -> bool:
        verdict = [item for item in self.setup if item[0] not in RECORDED_ONLY]
        own = [item for item in held.setup if item[0] not in RECORDED_ONLY]
        return own != verdict or dict(held.power) != dict(self.power)

    def edge(self, core: int, klass) -> int:
        if klass.value == "2t" and self.edges_2t is not None:
            return self.edges_2t[core]
        return self.edges[core]

    def stacked(self, vector: dict[int, int], lane: int | None = None) -> bool:
        return any(
            (lane is None or lane in lanes) and sum(abs(vector.get(core, 0)) for core in cores) > limit
            for lanes, cores, limit in self.stacks
        )

    def stage_of(self, spec) -> Stage:
        flow = self.state.flow
        return flow.bisect.entry if spec.stage is Stage.BISECT and flow is not None and flow.bisect else spec.stage

    def verdict_for(self, spec) -> Report:
        vector = dict(spec.vector)
        load = spec.load.value if spec.load is not None else None
        if load == "soak":
            return Report(Group.PASS, spec.seconds)
        if load == "memory":
            if self.memory_skip:
                return Report(Group.PASS, 0.0, skipped=self.memory_skip)
            edges = self.edges_memory or self.edges
            failing = tuple(core for core, value in vector.items() if value < edges[core])
            if not failing and not self.stacked(vector):
                return Report(Group.PASS, spec.seconds)
            return Report(Group.SILICON, spec.seconds, named=failing)
        if load in ("hot", "burst", "warm", "idle"):
            edges = (self.edges_hot if load == "hot" else self.edges_transient) or self.edges
            if self.edges_endurance is not None and self.stage_of(spec) is Stage.ENDURANCE:
                edges = self.edges_endurance
            failing = tuple(core for core, value in vector.items() if value < edges[core])
            if not failing and not self.stacked(vector):
                return Report(Group.PASS, spec.seconds)
            working = tuple(vector) if load == "hot" else failing or tuple(vector)
            context = FailContext(steady=load == "hot", working=working, paused=False, mhz=5000.0, tctl=70.0)
            named = failing if self.names_cores else ()
            return Report(Group.SILICON, spec.seconds, context=context, named=named)
        failed = spec.value + self.max_point() < self.edge(spec.core, spec.klass) or self.stacked(vector, spec.core)
        return Report(Group.SILICON if failed else Group.PASS, spec.seconds)

    def deliver(self, report: Report | None = None) -> None:
        if self.worker is None:
            raise Broken("no worker to report")
        worker, self.worker = self.worker, None
        self.post(self.ended(worker, report))

    def ended(self, worker: InFlight, report: Report | None = None, cut: bool = False) -> WorkerReported | CoNotHeld:
        moved = self.moved_during(worker, report)
        return moved if moved is not None else self.returned(worker, report, cut)

    def moved_during(self, worker: InFlight, report: Report | None = None) -> CoNotHeld | None:
        """What comes in place of the report of a test during which a core's CO moved, as the rig compares it."""
        slept = report is not None and report.group is Group.SLEPT
        read = World(cpus_of=self.layout.cpus_of, co_now=tuple(sorted(self.co.items())), gap_grew=slept)
        problem = co_problem(self.state, tuple(sorted(self.resident.items())), read)
        if problem is None:
            return None
        self.failure_due = False
        return CoNotHeld(worker.token, *problem, () if report is None else report.evidence)

    def linger_report(self) -> None:
        """The test the program had stopped waiting for ends after all. When its report is a failure, the stock marker
        a database failure wrote in the meantime is written again to say so."""
        worker, self.lingering = self.lingering, None
        moved = self.moved_during(worker)
        if moved is not None:
            self.post(moved)
            return
        report = self.verdict_for(worker.spec)
        self.failure_due = self.state.lifecycle in HELD and grade(self.state, worker.spec, report)[1].failed
        pause = self.state.pause
        if self.failure_due and pause is not None and pause.reason is PauseReason.DATABASE:
            self.marked_no_failure = False
        self.post(WorkerReported(worker.token, report))

    def dropped(self, token: int) -> bool:
        s = self.state
        if s.lifecycle not in (Lifecycle.RUNNING, Lifecycle.PAUSING) or not isinstance(s.slot, InFlight):
            return False
        told_setup = LIES["World.setup"](self, self)["setup"] if "World.setup" in self.lies else self.reads()
        verdict = [item for item in told_setup if item[0] not in RECORDED_ONLY]
        moved = [item for item in self.expects(s) if item[0] not in RECORDED_ONLY] != verdict or dict(s.power) != dict(
            self.power
        )
        return s.slot.token == token and moved

    def returned(self, worker: InFlight, report: Report | None = None, cut: bool = False) -> WorkerReported:
        token, spec = worker.token, worker.spec
        report = report if report is not None else self.verdict_for(spec)
        self.failure_due = False
        if self.dropped(token):
            self.now += report.seconds
            self.last_report = report
            return WorkerReported(token, report)
        self.failure_due = grade(self.state, spec, report)[1].failed
        if self.flight is not None:
            self.flight = (spec, report)
        graded = report if cut else self.suspected(spec, report)
        lost = self.faults.fail_commits > 0
        self.judge_validation(spec, graded, cut)
        if not cut and not lost:
            self.passed(spec, graded)
        if not cut and spec.stage is Stage.TRANSIENT and (not lost or graded.group is Group.SILICON):
            self.ran_transient(spec, graded)
        isolated = all(value == 0 for core, value in spec.vector if core != spec.core)
        if graded.group is Group.SILICON and spec.stage.value in ("search", "live1"):
            if spec.value != 0:
                self.failed_at.add((spec.core, spec.value))
            elif isolated:
                self.stock_fail_owed.add(spec.core)
        if remembered(spec):
            replay = replay_of(spec, self.epoch)
            failed = graded.group is Group.SILICON or (graded.group is Group.ENVIRONMENT and spec.load is Load.SOAK)
            if failed and not cut:
                self.failed_once_more(spec)
            if failed:
                self.failed_allcore.add(replay)
                self.replayed_once.discard(replay)
            elif graded.group is Group.PASS and not graded.evidence and not graded.skipped and not lost:
                self.passed_at(spec)
        self.now += report.seconds
        self.last_report = report
        if graded is not report:
            self.check_graded(token, report, graded)
        if report.program_faults is not None:
            bare = replace(report, program_faults=None)
            seen = transition(self.state, WorkerReported(token, report), self.world())
            if seen != transition(self.state, WorkerReported(token, bare), self.world()):
                raise Broken(f"the machine's transition read the report's program faults: {report.program_faults}")
        return WorkerReported(token, report)

    def suspected(self, spec, report: Report, state: SessionState | None = None) -> Report:
        """A suspect graded as the session must grade it: one that came with a machine check is the record's to
        judge; one at the session's baseline with the Curve Shaper at 0 marks its outcome software; one of an outcome
        so marked, or the first at its core and value, or at its vector for an all-core load or a Bisect slot, is no
        verdict; the second there fails it. The strikes and marks are the world's own, kept across the session's
        lineage as far as its stored state kept them, with what a resume into `state` reads in the row of a test whose
        state was lost (SUSPECT.explorer)."""
        if report.group is not Group.SUSPECT or report.evidence:
            return report
        s, struck = self.state if state is None else state, self.struck
        whole = remembered(spec)
        at = spec.vector if whole else ((spec.core, spec.value),)
        base = s.baseline if whole else ((spec.core, dict(s.baseline)[spec.core]),)
        if report.suspect in struck.software or (at == base and not s.shaper):
            self.struck = replace(struck, software=struck.software | {report.suspect})
            return replace(report, group=Group.APPARATUS)
        if any(where == at and outcome not in struck.software for outcome, where in struck.first):
            return replace(report, group=Group.SILICON)
        self.struck = replace(struck, first=struck.first | {(report.suspect, at)})
        return replace(report, group=Group.APPARATUS)

    def check_graded(self, token: int, report: Report, graded: Report) -> None:
        """The session moves on a suspect exactly as on a report of the group the world graded it, save the strikes
        and marks it keeps and a survival it never marks for a suspect (SUSPECT.explorer)."""
        world = self.world()
        seen = transition(self.state, WorkerReported(token, report), world).state
        meant = transition(self.state, WorkerReported(token, replace(graded, suspect="")), world).state
        if unstruck(seen) != unstruck(meant):
            raise Broken(f"a suspect the world grades {graded.group.value} moved the session otherwise: {report}")

    def passed(self, spec, report: Report) -> None:
        if report.group is not Group.PASS or report.skipped or any(ev.core == spec.core for ev in report.evidence):
            return
        if spec.stage is Stage.SEARCH:
            found = (spec.klass, ground(self.state.setup, UNSEEN_BY[spec.klass]), spec.core, spec.value)
            self.passes[found] = min(self.state.config.k(spec.klass), self.passes.get(found, 0) + 1)
        hot = spec.load is Load.HOT and spec.stage in (Stage.STEADY, Stage.TIGHTEN, Stage.ENDURANCE)
        if hot and not report.evidence:
            self.hot = self.hot | {(whole_ground(self.state), spec.vector)}

    def passed_at(self, spec) -> None:
        if spec.load not in ALLCORE_LOADS:
            return
        for record in [record for record in self.failed_allcore if (record[0], record[4]) == (spec.vector, self.epoch)]:
            if record in self.replayed_once:
                self.failed_allcore.discard(record)
                self.replayed_once.discard(record)
            else:
                self.replayed_once.add(record)

    def ran_transient(self, spec, report: Report) -> None:
        found = (whole_ground(self.state), spec.vector)
        if report.group is Group.PASS and not report.evidence and not report.skipped:
            clean = self.transient_run.pop(found, 0.0) + report.seconds
            if clean >= self.state.config.transient_window_s:
                self.windows = self.windows | {found}
            else:
                self.transient_run[found] = clean
        elif report.group is Group.SILICON:
            self.transient_run.pop(found, None)

    def check_proven(self, s: SessionState) -> None:
        """A core completes at or behind a value it passed alone in k Search tests of each class the session runs,
        and its values at or behind a vector that passed a clean HOT test and one that ran a whole transient window,
        each on the facts that proof stands on, so no step that calls a value proven skips its proof and no continue
        keeps one its new setup voids (L05.explorer, L24.reproof.explorer, L12.window.explorer)."""
        cpus = dict(self.layout.cpus_of)
        classes = (Klass.T1, Klass.T2) if all(len(cpus[r.core]) >= 2 for r in s.cores) else (Klass.T1,)
        for klass in classes:
            k = s.config.k(klass)
            on = ground(s.setup, UNSEEN_BY[klass])
            for r in s.cores:
                proven = [
                    value
                    for (kind, at, core, value), n in self.passes.items()
                    if (kind, at, core, n) == (klass, on, r.core, k)
                ]
                if r.value and not any(value <= r.value for value in proven):
                    raise Broken(
                        f"completed with core {r.core} at {r.value}, behind no value passed {k} times in {klass}"
                    )
        finals = dict(held(s))
        on = whole_ground(s)
        if not any(at == on and all(value <= finals[core] for core, value in vector) for at, vector in self.hot):
            raise Broken(f"completed with values {finals} behind no vector that passed a clean HOT test on its setup")
        if not any(at == on and all(value <= finals[core] for core, value in vector) for at, vector in self.windows):
            raise Broken(f"completed with values {finals} behind no vector that ran a whole transient window on it")

    def failed_once_more(self, spec) -> None:
        if spec.vector in self.failed_vectors:
            self.failed_twice.add(spec.vector)
        if spec.stage is Stage.BISECT:
            self.failed_slots.add(spec.vector)
        self.failed_vectors.add(spec.vector)

    def barring(self, values: dict[int, int]) -> tuple[tuple[int, int], ...] | None:
        """A failure bars values at or past it on every core it moved until two clean all-core tests at it pass in its
        epoch, unless it failed twice (D118.again) or in a Bisect slot (D116), which nothing clears."""
        uncleared = {record[0] for record in self.failed_allcore}
        return next(
            (
                vector
                for vector in sorted(uncleared | self.failed_twice | self.failed_slots)
                if any(value for _, value in vector) and all(values[core] <= value for core, value in vector)
            ),
            None,
        )

    def journaled(self, session: int, core: int, value: int, confirmed: bool) -> None:
        envelope = self.proven.get(core, ())
        survived = value == 0 or (bool(envelope) and value >= min(envelope))
        self.journal_seq += 1
        self.wrote_in_boot.add(core)
        row = JournalRow(self.journal_seq, session, core, value, str(self.boot), None, confirmed, survived, False, "")
        self.journal = kept_rows((*self.journal, row))
        if survived:
            self.survived(core, value)

    def mark_survived(self, exclude: set[int]) -> None:
        latest = {row.core_id: row.id for row in self.journal}
        marked = [
            row
            for row in self.journal
            if latest[row.core_id] == row.id and row.confirmed and row.core_id not in exclude
        ]
        self.journal = tuple(replace(row, survived=True) if row in marked else row for row in self.journal)
        for row in marked:
            self.survived(row.core_id, row.value)

    def retract(self, st: Stored) -> None:
        bounds = {r.core: r.fb for r in st.cores}
        self.proven = {
            core: tuple(v for v in values if bounds.get(core) is None or v > bounds[core])
            for core, values in self.proven.items()
        }

    def fire(
        self, evidence: tuple[Evidence, ...] = (), problem: str | None = None, theirs: tuple[Evidence, ...] = ()
    ) -> None:
        if self.timer is None:
            raise Broken("no timer to fire")
        token, due = self.timer
        self.timer = None
        self.now = max(self.now, due)
        if self.state.session_id in self.unread:
            self.unread.discard(self.state.session_id)
            self.post(KernelLogRead(token, evidence, problem, theirs=theirs))
            return
        self.post(ContinuationDue(token))

    def raise_in_runner(self) -> None:
        if self.worker is None:
            raise Broken("no test runner to raise")
        self.worker = None
        self.post(InternalError("the test runner raised RuntimeError('injected')"))

    def crash(self, evidence: tuple[Evidence, ...] = (), shared: bool = False, blamed: bool = True) -> None:
        st = self.db
        if st is not None and st.status == "running" and st.flow is not None and st.flow.validating == held(st):
            self.owed.add(None)
        if self.worker is not None and remembered(self.worker.spec) and blamed and not shared:
            self.failed_allcore.add(replay_of(self.worker.spec, self.epoch))
            self.replayed_once.discard(replay_of(self.worker.spec, self.epoch))
            self.failed_once_more(self.worker.spec)
        if self.worker is not None and self.worker.spec.stage is Stage.BISECT:
            self.crashed_bisect = True
        self.died_between_slots = at_baseline_between_slots(st, self.co)
        self.crash_note = (evidence, shared)
        session = 0 if st is None else st.session_id
        left = {core: unproven(may, session) for core, may in may_hold(self.journal).items()}
        self.dead_suspects = tuple(sorted((core, held.value) for core, held in left.items() if held is not None))
        self.dead_away = self.read_away()
        self.dead_journal = self.journal
        self.journal = ()
        self.state = SessionState()
        self.struck = self.struck_stored
        self.worker = None
        self.timer = None
        self.unread = set()
        self.then = None
        self.boot_resume_due = True
        self.dead_co = dict(self.co)
        self.lingering = None
        self.boot += 1
        self.co = dict(self.bios)
        self.booted, self.booted_unstored, self.wrote_in_boot = {}, {}, set()
        self.resident = {}
        self.outside = set()
        self.shaper_written = None
        self.shaper_outside = False

    def crash_while_writing(self) -> None:
        """The next step's values land on the cores and the machine dies before the state that explains them is
        stored."""
        self.faults.dies_at_commit = True
        with contextlib.suppress(Died):
            self.fire()
        self.faults.dies_at_commit = False
        self.crash()

    def result_unstored(self, report: Report | None = None) -> None:
        """The test in flight ends and its result is written; the state that judges it is not stored."""
        self.faults.dies_at_commit = True
        with contextlib.suppress(Died):
            self.deliver(report)
        self.faults.dies_at_commit = False

    def stored_then_died(self, report: Report | None = None) -> None:
        """The test in flight ends and the state that judges it is stored; the machine dies before the writes that
        follow that state land, so each core still holds what the test ran it at."""
        self.faults.dies_after_commit = True
        with contextlib.suppress(Died):
            self.deliver(report)
        self.faults.dies_after_commit = False

    def progress(self) -> bool:
        if self.worker is not None:
            self.deliver()
            return True
        if self.timer is not None:
            self.fire()
            return True
        return False


def run_to_rest(fake: Fake, limit: int) -> int:
    moves = 0
    while fake.progress():
        moves += 1
        if moves > limit:
            raise Broken(f"no rest after {limit} moves: {fake.state.lifecycle} {fake.state.flow}")
    return moves


def _first_core(fake: Fake, _: object) -> int:
    return fake.layout.cpus_of[0][0]


def _apart(fake: Fake) -> bool:
    return fake.stored_boot != fake.boot


LIES: dict[str, Callable[[Fake, object], dict[str, object]]] = {
    "World.preflight_refusal": lambda fake, _: {"preflight_refusal": "another tool holds the heavy-test lock"},
    "World.preflight_warnings": lambda fake, _: {
        "preflight_warnings": ("the running kernel is not the one the last session saw",)
    },
    "World.stored_unread": lambda fake, _: {"stored": None, "stored_unread": "the stored session could not be read"},
    "World.newest": lambda fake, world: {
        "newest": None
        if world.newest is None
        else replace(world.newest, base_co=tuple((core, -1) for core, _ in fake.layout.cpus_of))
    },
    "World.newest_unread": lambda fake, world: {
        "newest": None,
        "newest_unread": 1 if world.newest is None else world.newest.session_id,
    },
    "World.stored_crash_suspects": lambda fake, world: {
        "stored_crash_suspects": (_first_core(fake, world),) if _apart(fake) else world.stored_crash_suspects
    },
    "World.stored_end_unread": lambda fake, world: {
        "stored_end_unread": "the stored end of the session could not be read"
        if _apart(fake)
        else world.stored_end_unread
    },
    "World.completed_unread": lambda fake, _: {"completed_unread": "the completed sessions could not be read"},
    "World.split": lambda fake, _: {"split": "core 0 has no single-core pass with covered seconds"},
    "World.co_now": lambda fake, _: {"co_now": tuple((core, None) for core, _ in fake.layout.cpus_of)},
    "World.temperature_c": lambda fake, _: {"temperature_c": None},
    "World.two_t_problem": lambda fake, _: {"two_t_problem": "the 2T class needs a second thread on every core"},
    "World.gap_grew": lambda fake, _: {"gap_grew": True},
    "CrashEvidenceRead.other_session_wrote": lambda fake, read: {
        "other_session_wrote": read.other_session_wrote
        or (not read.same_boot and fake.db is not None and fake.db.status in ("aborted", "quarantined"))
    },
    "CrashEvidenceRead.kernel_problem": lambda fake, _: {
        "kernel_problem": "the kernel log of the last boot could not be read"
    },
    "CrashEvidenceRead.log_due": lambda fake, read: {"log_due": read.same_boot},
    "CrashEvidenceRead.end_unread": lambda fake, read: {
        "end_unread": "the end of the last boot could not be read" if read.dirty_end else read.end_unread
    },
    "CrashEvidenceRead.program_faults": lambda fake, _: {"program_faults": ("wireplumber[2884]: segfault at 0",)},
    "KernelLogRead.program_faults": lambda fake, _: {"program_faults": ("wireplumber[2884]: segfault at 0",)},
    "Evidence.charged": lambda fake, evidence: {"charged": fake.dead_co.get(evidence.core, fake.co.get(evidence.core))},
    "World.bios_co": lambda fake, _: {"bios_co": tuple((core, None) for core, _ in fake.layout.cpus_of)},
    "World.setup": lambda fake, world: {"setup": tuple((name, UNREADABLE) for name, _ in world.setup)},
    "CrashEvidenceRead.co_now": lambda fake, _: {"co_now": tuple((core, None) for core, _ in fake.layout.cpus_of)},
}


def told(value: object, lies: tuple[str, ...], fake: Fake) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        kind = type(value).__name__
        changes = {}
        for f in fields(value):
            inner = getattr(value, f.name)
            changed = told(inner, lies, fake)
            if changed is not inner:
                changes[f.name] = changed
        for lie in lies:
            if lie.partition(".")[0] == kind:
                changes.update(LIES[lie](fake, value))
        return replace(value, **changes) if changes else value
    if isinstance(value, tuple):
        items = tuple(told(item, lies, fake) for item in value)
        return items if any(a is not b for a, b in zip(items, value, strict=True)) else value
    return value


def fresh(cores: int, edges: list[int], domains: int = 1, smt: bool = True, bios: int = 0, **cfg) -> Fake:
    from corecycler.tuner.machine.types import Mode
    from corecycler.tuner.orders import default_method

    layout = Layout.make(cores, domains, smt)
    selected = cfg.pop("selected", tuple(range(cores)))
    method = cfg.pop("method", default_method(selected, dict(layout.domain_of)))
    config = MachineConfig(Mode.CO, method, selected, **{"safety_margin": 0, **cfg})
    return Fake(layout, dict(enumerate(edges)), {c: bios for c in range(cores)}, config=config)


def start(fake: Fake, session_id: int = 1, seed: int = 7) -> None:
    fake.post(Start(fake.config, session_id, seed, acknowledged=True))


__all__ = [
    "Abort",
    "Broken",
    "Close",
    "Evidence",
    "Fake",
    "Faults",
    "Group",
    "PauseRequest",
    "Report",
    "Resume",
    "fresh",
    "replace",
    "run_to_rest",
    "start",
]


def save_machine_session(
    db, root, status: str, session_id: int | None = None, cpu: str = "cpu-1", cores: int = 2
) -> Stored:
    from corecycler.tuner.live import Identity, Store
    from corecycler.tuner.machine.session import stored
    from tests._machine import this_boot

    fake = fresh(cores, [-3, -2][:cores], 1, max_offset=-5, k_1t=1)
    start(fake)
    saved = replace(stored(fake.state), status=status)
    if session_id is not None:
        saved = replace(saved, session_id=session_id)
    Store(db, root / "state", Identity("bios-1", cpu, None)).save(saved, this_boot())
    return saved


UNREADABLE_ROWS = (
    ("json_remove(machine_json, '$.base_co')", "KeyError('base_co')"),
    (
        "json_set(machine_json, '$.flow.allcore', json('[1]'))",
        "AttributeError(\"'list' object has no attribute 'items'\")",
    ),
)

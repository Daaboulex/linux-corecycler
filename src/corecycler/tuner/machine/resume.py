from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from corecycler.tuner.machine.allcore import round_members
from corecycler.tuner.machine.bisect import current_group
from corecycler.tuner.machine.types import ALLCORE, CrashEvidenceRead, Evidence, SessionState, Stage

if TYPE_CHECKING:
    from collections.abc import Mapping

    from corecycler.tuner.machine.types import Stored


@dataclass(frozen=True, slots=True)
class Attribution:
    convict: tuple[int, ...] = ()
    held: int | None = None
    incident: bool = False
    flow_crash: bool = False
    lost: int | None = None
    evidence: tuple[Evidence, ...] = ()
    suspected_at: tuple[tuple[int, int], ...] = ()
    theirs: tuple[Evidence, ...] = ()


def resident(s: SessionState, core: int) -> int:
    flow = s.flow
    owned = {r.core: r for r in s.cores}
    if core not in owned:
        raise KeyError(f"core {core} is not owned by this session")
    rec = owned[core]
    if flow.stage is Stage.SEARCH:
        return rec.value if rec.in_test else s.baseline_of(core)
    if flow.stage is Stage.LIVE1:
        return s.baseline_of(core) if flow.live1 is not None and flow.live1.solo is not None else rec.value
    if flow.stage is Stage.BISECT:
        run = flow.bisect
        if core not in current_group(run) or not any(r.in_test for r in s.cores):
            return s.baseline_of(core)
        return rec.value if run.rerun is not None else dict(run.values)[core]
    if flow.stage in ALLCORE or flow.stage is Stage.MEMORY:
        if not rec.in_test:
            return s.baseline_of(core)
        cursor = flow.allcore
        trial = flow.stage is Stage.TIGHTEN and cursor is not None and core in round_members(s.cores, s.config, cursor)
        return rec.value - s.config.fine_step if trial else rec.value
    return s.config.kept(rec.value) if flow.applied else s.baseline_of(core)


def at_death(s: SessionState, e: CrashEvidenceRead, core: int) -> int:
    """What a core held when the boot before this one ended: what that boot's CO journal shows on it, which the stored
    state can be one write behind, the machine having died before the commit, or ahead of, a failed value still being
    on the core; where the journal shows nothing for the core, what the stored state says."""
    return dict(e.died_at).get(core, resident(s, core))


def expected_on(
    s: SessionState | Stored, booted: Mapping[int, int], written: Mapping[int, int], same_boot: bool
) -> dict[int, int | None]:
    """What each core reads unless another program wrote it in this boot: what the tool last put on a core of the
    session, by any session's records, else the first value read there in this boot, else what stood there when the
    session last ran in it. A core this boot's records say nothing of has no entry."""
    baseline = dict(s.baseline)
    stood = dict(s.base_co) if same_boot else {}
    return {**stood, **{core: value for core, value in {**booted, **written}.items() if core in baseline}}


def lost_by_the_database(e: CrashEvidenceRead) -> bool:
    """The database fell behind a marker that does not say no failure was due, so the test in flight counts as
    failed. A failure the test's own row holds counts without it."""
    return e.stale_db and not e.no_failure


def outside_judged(
    s: SessionState, evidence: tuple[Evidence, ...], theirs: tuple[Evidence, ...]
) -> tuple[tuple[Evidence, ...], tuple[Evidence, ...]]:
    """The records to judge and the ones at a value the tuner did not write. A record of a core the session does not
    tune is judged whoever set that core's value: no write of another program's is watched for there, so the record
    itself has to hold the session."""
    tuned = {r.core for r in s.cores}
    return (*evidence, *(ev for ev in theirs if ev.core not in tuned)), tuple(ev for ev in theirs if ev.core in tuned)


def each_once(
    held: tuple[Evidence, ...], logged: tuple[Evidence, ...], theirs: tuple[Evidence, ...]
) -> tuple[Evidence, ...]:
    """The records to judge of a test's own row and of the kernel log, which holds a copy of each. The log's stands,
    being charged by the moment it was logged, where the row knows only which test ran then; the row's stands where the
    log has no copy or cannot place it."""
    log, only_held = [*logged], []
    uncopied = [*logged, *theirs]
    for own in held:
        copies = [ev for ev in uncopied if (ev.core, ev.corrected) == (own.core, own.corrected)]
        copy = min(copies, key=lambda ev, at=own.charged: (ev.charged != at, ev.charged is not None), default=None)
        if copy is not None:
            uncopied.remove(copy)
        if copy is None or copy.charged is None:
            only_held.append(own)
        if copy is not None and copy.charged is None:
            log.remove(copy)
    return (*only_held, *log)


def attribute(
    s: SessionState, e: CrashEvidenceRead, blamed: tuple[int, ...] | None, held: tuple[Evidence, ...]
) -> Attribution:
    """`blamed` are the cores a failure speaks against by itself that the test in flight reported and the stored state
    never judged, none where it can be of any core, and None without such a failure; `held` are the records the test's
    row holds, charged to the values it ran at."""
    logged, theirs = outside_judged(s, e.evidence, e.theirs)
    in_test = tuple(r.core for r in s.cores if r.in_test)
    failed = in_test[0] if in_test and blamed is not None else None
    owed = in_test[0] if in_test and e.in_flight is not None and lost_by_the_database(e) else failed
    if e.other_session_wrote and not e.same_boot:
        return Attribution(lost=failed, evidence=each_once(held, (), theirs))
    if e.stale_db and not e.same_boot:
        unplaced = each_once(held, tuple(replace(ev, charged=None) for ev in logged), theirs)
        judged = (*unplaced, *(replace(ev, charged=None) for ev in theirs))
        at_stock = tuple(replace(ev, charged=ev.charged or 0) for ev in judged)
        return Attribution(lost=owed, incident=e.dirty_end, evidence=at_stock)
    evidence = each_once(held, logged, theirs)
    if e.same_boot or not e.dirty_end:
        return Attribution(lost=owed, evidence=evidence, theirs=theirs)
    crashed = _crashed(s, replace(e, evidence=evidence, theirs=theirs), () if blamed is not None else in_test)
    if failed is None or _judges(crashed.convict, blamed):
        return crashed
    return replace(crashed, lost=failed)


def _judges(convicted: tuple[int, ...], blamed: tuple[int, ...]) -> bool:
    """Whether a crash has judged a failure: it convicted every core the failure speaks against or, where the failure
    can be of any core, one at all. Counted besides, the failure would back a convicted core off a second time."""
    return set(blamed) <= set(convicted) if blamed else bool(convicted)


def _crashed(s: SessionState, e: CrashEvidenceRead, in_test: tuple[int, ...]) -> Attribution:
    """Who a dirty end is charged to, `in_test` naming the cores whose test the machine died in. A core that was read
    with another program's value when its boot ended counts as one this session does not own; a record the journal
    places at a value off stock the tool wrote on such a core is judged at that value and convicts nothing."""
    tuned = {r.core for r in s.cores}
    owned = tuned - set(e.unowned_at_death)
    in_test = tuple(core for core in in_test if core in owned)
    held = next(
        (
            i
            for i, ev in enumerate(e.evidence)
            if not ev.corrected and ev.core not in owned and (not ev.charged or ev.core not in tuned)
        ),
        None,
    )
    records = e.evidence if held is None else (*e.evidence[:held], *e.evidence[held + 1 :])
    at_theirs = next((ev.core for ev in e.theirs if not ev.corrected), None)
    others = tuple(ev for ev in records if ev.corrected or ev.core not in owned)
    uncorrected = [ev for ev in records if not ev.corrected and ev.core in owned]
    bounds = {r.core: r.fb for r in s.cores}
    stage = s.flow.stage
    slot = current_group(s.flow.bisect) if stage is Stage.BISECT and in_test else ()
    full_set = stage is Stage.BISECT and slot == s.flow.bisect.universe
    convicted = tuple(
        dict.fromkeys(
            ev.core
            for ev in uncorrected
            if not full_set
            and at_death(s, e, ev.core) != 0
            and ev.charged != 0
            and (ev.charged is None or bounds[ev.core] is None or ev.charged > bounds[ev.core])
        )
    )
    read = Attribution(evidence=others + tuple(uncorrected), theirs=e.theirs)
    if held is not None:
        return replace(read, convict=convicted, held=e.evidence[held].core)
    if at_theirs is not None:
        return replace(read, convict=convicted, held=at_theirs)
    if convicted:
        return replace(read, convict=convicted)
    if e.shared_uncorrected and not uncorrected:
        return replace(read, incident=True)
    if len(slot) == 1:
        return replace(read, convict=slot)
    if stage is Stage.SEARCH and len(in_test) == 1:
        return replace(read, convict=in_test)
    suspects = () if stage is Stage.BISECT else tuple(suspect for suspect in e.suspects if suspect[0] in owned)
    if suspects:
        return replace(read, convict=tuple(core for core, _ in suspects), suspected_at=suspects)
    if in_test:
        return replace(read, flow_crash=True)
    return replace(read, incident=e.was_running)

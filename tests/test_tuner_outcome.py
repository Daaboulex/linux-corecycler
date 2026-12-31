"""How good the values are that a session ends on, measured against simulated cores whose true limits are known and
whose failures come by chance. The rule tests hold a core to one sharp limit; here a value a count too deep passes most
short tests, as it does on real silicon."""

from __future__ import annotations

import random
import statistics
from dataclasses import dataclass, field

import pytest

from corecycler.tuner.machine.session import ALLCORE_LOADS
from corecycler.tuner.machine.types import FailContext, Lifecycle, Load
from tests._tuner_world import Fake, Group, Report, final_values, fresh, held, start

CPUS = 12
CORES = 4
HOUR = 3600.0
OFTENER_PER_COUNT = 1.75
"""The failures of a recorded session fit a rate that grows 1.5 to 2.5 times with each count deeper."""
MILDER = {
    "one core at a time": {"1t": 0, "2t": 1, "hot": 4, "burst": 1, "warm": 3, "idle": 3, "memory": 8},
    "all cores at once": {"1t": 0, "2t": 0, "hot": -3, "burst": -1, "warm": -2, "idle": 0, "memory": 3},
}
"""How many counts deeper than one thread each load holds, by what limits the CPU."""
IN_USE = {"1t": 0.3, "hot": 0.1, "burst": 0.1, "warm": 0.1, "idle": 0.4}
NO_LIMIT = -999

type Limits = dict[int, dict[str, float]]


def true_limits(rng: random.Random, limited_by: str) -> Limits:
    """The offset at which each load fails once an hour on each core."""
    bases = {core: rng.uniform(-36, -12) for core in range(CORES)}
    return {
        core: {load: base - rng.gauss(deeper, 2) for load, deeper in MILDER[limited_by].items()}
        for core, base in bases.items()
    }


def failures_a_second(limits: Limits, core: int, load: str, value: int) -> float:
    return min(1.0, OFTENER_PER_COUNT ** (limits[core][load] - value) / HOUR)


def hours_between_errors(limits: Limits, values: dict[int, int]) -> float:
    """With the CPU always as busy as the stress programs keep it, one core at a time under the one-thread load."""
    a_second = sum(
        share / (CORES if load == "1t" else 1) * failures_a_second(limits, core, load, value)
        for core, value in values.items()
        for load, share in IN_USE.items()
    )
    return 1 / a_second / HOUR


@dataclass
class ByChance(Fake):
    limits: Limits = field(default_factory=dict)
    rng: random.Random = field(default_factory=random.Random)

    def verdict_for(self, spec) -> Report:
        together = spec.load in ALLCORE_LOADS or spec.load is Load.MEMORY
        load = spec.klass.value if not together else "idle" if spec.load is Load.SOAK else spec.load.value
        running = dict(spec.vector) if together else {spec.core: spec.value}
        fails_at = {
            core: self.rng.expovariate(failures_a_second(self.limits, core, load, value))
            for core, value in running.items()
        }
        core = min(fails_at, key=fails_at.__getitem__)
        if fails_at[core] >= spec.seconds:
            return Report(Group.PASS, spec.seconds)
        named = (core,) if together and self.rng.random() < 0.5 else ()
        context = FailContext(steady=load == "hot", working=tuple(running), paused=False) if together else None
        return Report(Group.SILICON, fails_at[core], context=context, named=named)


def tuned(seed: int, limited_by: str) -> ByChance:
    plain = fresh(CORES, [NO_LIMIT] * CORES, safety_margin=5)
    limits = true_limits(random.Random(seed), limited_by)
    given = {name: getattr(plain, name) for name in plain.__dataclass_fields__}
    cpu = ByChance(**given, limits=limits, rng=random.Random(seed + 1000))
    start(cpu, seed=seed)
    while cpu.progress():
        pass
    return cpu


def one_core_at_a_time(limits: Limits, seed: int, hours: float) -> dict[int, int]:
    """The plain method: every core from -30, a count milder at each failure, round after round for the same hours."""
    rng, spent, values = random.Random(seed + 2000), 0.0, dict.fromkeys(limits, -30)
    while spent < hours * HOUR:
        for core, value in values.items():
            fails_at = rng.expovariate(failures_a_second(limits, core, "1t", value))
            values[core] = min(0, value + (fails_at < 360))
            spent += min(fails_at, 360)
    return values


def deepest_that_holds(limits: Limits, core: int, hours: float) -> int:
    value = 0
    while value > -50 and hours_between_errors({core: limits[core]}, {core: value - 1}) >= hours:
        value -= 1
    return value


@pytest.mark.req("OUTCOME.chance")
@pytest.mark.parametrize("limited_by", MILDER)
def test_what_a_session_leaves_holds_far_longer_than_what_passed_on_cores_that_fail_by_chance(limited_by):
    left, passed, tuning, plain, given_away = [], [], [], [], []
    for seed in range(CPUS):
        cpu = tuned(seed, limited_by)
        assert cpu.state.lifecycle is Lifecycle.COMPLETED
        tuning.append(cpu.now / HOUR)
        final = final_values(cpu.state)
        left.append(hours_between_errors(cpu.limits, final))
        passed.append(hours_between_errors(cpu.limits, dict(held(cpu.state))))
        plain.append(hours_between_errors(cpu.limits, one_core_at_a_time(cpu.limits, seed, tuning[-1])))
        given_away += [value - deepest_that_holds(cpu.limits, core, 1000) for core, value in final.items()]
    assert statistics.median(left) > 8 * statistics.median(passed)
    assert statistics.median(left) > statistics.median(tuning)
    assert statistics.median(passed) > statistics.median(plain)
    assert statistics.median(given_away) <= 0

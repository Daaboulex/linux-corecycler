from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from corecycler.monitor.cpu_usage import CPUUsageReader
from corecycler.monitor.msr import MSRReader
from corecycler.monitor.power import PowerMonitor
from corecycler.smu.pmtable import PMTableData, PMTableReader, core_reads, stretch_pct

if TYPE_CHECKING:
    from collections.abc import Collection

    from corecycler.engine.topology import CPUTopology
    from corecycler.monitor.frequency import Clocks
    from corecycler.monitor.hwmon import CoreRead, SensorRead, Sensors


SLEPT_S = 0.1


def asleep_seconds() -> float:
    """How long the machine has slept since it booted."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)


@dataclass(frozen=True, slots=True)
class Tick:
    clocks: dict[int, float | None]
    ceilings: dict[int, float | None]
    sensed: SensorRead
    package_watts: float | None
    usage: dict[int, float]
    stretch: dict[int, float]
    core_watts: dict[int, float]
    pm: PMTableData | None
    cores: tuple[CoreRead, ...] = ()


def first_cpus(topology: CPUTopology | None) -> list[int]:
    if topology is None:
        return []
    return [core.logical_cpus[0] for core in topology.cores.values() if core.logical_cpus]


class Ticker:
    def __init__(self, sensors: Sensors, clocks: Clocks) -> None:
        self.sensors = sensors
        self.clocks = clocks
        self.power = PowerMonitor()
        self.msr = MSRReader()
        self.usage = CPUUsageReader()
        self.pm = PMTableReader()
        self._asleep_before = asleep_seconds()

    def power_available(self) -> bool:
        return self.power.is_available() or self.msr.is_available()

    def read(self, cpus: list[int], core_ids: Collection[int] = ()) -> Tick:
        asleep_before, self._asleep_before = self._asleep_before, asleep_seconds()
        package = self.power.read_power_watts()
        if package is None and self.msr.is_available():
            package = self.msr.read_package_power()
        core_watts = {cpu: r.watts for cpu, r in self.msr.read_core_power(cpus).items()}
        if asleep_seconds() - asleep_before > SLEPT_S:  # equivalent-mutant(swap comparison): never exactly this long
            package, core_watts = None, {}
            self.power.forget()
            self.msr.forget()
        pm = self.pm.read()
        cores = () if pm is None else core_reads(pm, core_ids)
        return Tick(
            clocks=self.clocks.read(),
            ceilings=self.clocks.ceilings(),
            sensed=self.sensors.read(),
            package_watts=package,
            usage=self.usage.read(),
            stretch={
                core: pct
                for core, clock, effective, c0, _ in cores
                if (pct := stretch_pct(clock, effective, c0)) is not None
            },
            core_watts=core_watts,
            pm=pm,
            cores=cores,
        )

    def close(self) -> None:
        self.msr.close()

from __future__ import annotations

from types import SimpleNamespace

import pytest

from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.monitor import msr, power, tick
from corecycler.smu import pmtable
from tests._sensors import FakeClocks, FakeSensors


class FakePower:
    def __init__(self, watts):
        self.watts = watts

    def is_available(self):
        return self.watts is not None

    def read_power_watts(self):
        return self.watts

    def forget(self):
        pass


class FakeMsr:
    def __init__(self, available, package=None):
        self.available = available
        self.package = package
        self.asked: list[list[int]] = []
        self.closed = False

    def is_available(self):
        return self.available

    def read_package_power(self):
        return self.package

    def read_core_power(self, cpus):
        return {cpu: SimpleNamespace(watts=9.0) for cpu in cpus} if self.available else {}

    def forget(self):
        pass

    def close(self):
        self.closed = True


def pm_table(**cores):
    floats = [0.0] * (max(first for _, first, *_ in pmtable.CORE_ARRAYS) + pmtable.CORE_COUNT)
    for name, values in cores.items():
        for (_, first, *_), value in zip(pmtable.CORE_ARRAYS, values, strict=True):
            floats[first + int(name.removeprefix("core"))] = value
    return pmtable.PMTableData(raw_floats=floats, pm_table_version=pmtable.CORE_TABLE_VERSION)


def ticker(watts=None, msr=None, pm=None):
    t = tick.Ticker(FakeSensors(), FakeClocks({0: 5000.0}, {0: 5700.0}))
    t.power = FakePower(watts)
    t.msr = msr or FakeMsr(False)
    t.usage = SimpleNamespace(read=lambda: {0: 40.0})
    t.pm = SimpleNamespace(read=lambda: pm, is_available=lambda: True)
    return t


def test_a_tick_holds_one_read_of_every_source():
    reading = ticker(watts=95.0, msr=FakeMsr(True)).read([0, 2])
    assert reading.clocks == {0: 5000.0}
    assert reading.ceilings == {0: 5700.0}
    assert reading.sensed == FakeSensors().read()
    assert reading.package_watts == 95.0
    assert reading.usage == {0: 40.0}
    assert reading.core_watts == {0: 9.0, 2: 9.0}
    assert (reading.pm, reading.cores, reading.stretch) == (None, (), {})


@pytest.mark.req("O19.stretch")
def test_the_stretch_is_each_loaded_core_s_effective_clock_below_its_clock_from_the_pm_table():
    table = pm_table(core0=(5.0, 4.9, 100.0, 1.1), core3=(5.2, 5.2, 94.9, 1.0), core5=(5.0, 5.1, 95.0, 1.2))
    assert ticker(pm=table).read([0, 16], (*range(6), *range(8, 14))).stretch == {}
    reading = ticker(pm=table).read([0, 16], range(16))
    assert reading.pm is table
    assert reading.cores[0] == (0, 5000.0, 4900.0, 100.0, 1.1)
    assert reading.stretch == {0: pytest.approx(2.0), 5: 0.0}


def test_package_power_falls_back_to_the_msr_only_when_the_power_reader_has_none():
    assert ticker(watts=None, msr=FakeMsr(True, package=88.0)).read([]).package_watts == 88.0
    assert ticker(watts=95.0, msr=FakeMsr(True, package=88.0)).read([]).package_watts == 95.0
    assert ticker(watts=None, msr=FakeMsr(False, package=88.0)).read([]).package_watts is None


@pytest.mark.req("O19.watts.sleep")
@pytest.mark.parametrize("when", ["between two ticks", "early in a tick", "late in a tick"])
def test_no_power_is_shown_for_the_interval_a_suspend_falls_into(monkeypatch, when):
    asleep = [40.0]
    monkeypatch.setattr(tick, "asleep_seconds", lambda: asleep[0])

    def reads_while_it_sleeps(value):
        def read(*_):
            asleep[0] += 0.6
            return value

        return read

    msr = FakeMsr(True)
    t = ticker(watts=95.0, msr=msr)
    awake = t.read([0])
    assert (awake.package_watts, awake.core_watts) == (95.0, {0: 9.0})
    if when == "between two ticks":
        asleep[0] += 0.6
        spanning = t.read([0])
    elif when == "early in a tick":
        with monkeypatch.context() as sleeping:
            sleeping.setattr(t.power, "read_power_watts", reads_while_it_sleeps(28_800.0))
            spanning = t.read([0])
        after = t.read([0])
        assert (after.package_watts, after.core_watts) == (None, {})
    else:
        with monkeypatch.context() as sleeping:
            sleeping.setattr(msr, "read_core_power", reads_while_it_sleeps({0: SimpleNamespace(watts=19_800.0)}))
            spanning = t.read([0])
        after = t.read([0])
        assert (after.package_watts, after.core_watts) == (None, {})
    assert (spanning.package_watts, spanning.core_watts) == (None, {})
    assert (spanning.clocks, spanning.usage) == (awake.clocks, awake.usage)
    settled = t.read([0])
    assert (settled.package_watts, settled.core_watts) == (95.0, {0: 9.0})


@pytest.mark.req("O19.watts.sleep")
@pytest.mark.parametrize("source", ["rapl", "msr"])
def test_a_read_that_fails_right_after_a_suspend_leaves_no_later_interval_across_it(monkeypatch, tmp_path, source):
    asleep, now, joules = [0.0], [100.0], [9_000.0]
    monkeypatch.setattr(tick, "asleep_seconds", lambda: asleep[0])
    energy = tmp_path / "energy_uj"
    t = ticker(msr=msr.MSRReader() if source == "msr" else None)
    if source == "rapl":
        t.power = power.PowerMonitor()
        t.power._package_path, t.power._energy_range_uj = energy, 65_536_000_000
        monkeypatch.setattr(power.time, "monotonic", lambda: now[0])
    else:
        t.msr._available, t.msr._joules_per_tick = True, 1e-3
        monkeypatch.setattr(msr.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(t.msr, "_read_msr", lambda _cpu, _reg: joules[0] and int(joules[0] * 1000))

    def read_two_seconds_later(counted):
        now[0] += 2.0
        joules[0] = counted
        energy.unlink(missing_ok=True)
        if counted is not None:
            energy.write_text(f"{int(counted * 1e6)}")
        read = t.read([0])
        return read.package_watts, read.core_watts

    def shown(watts):
        return pytest.approx(watts), {0: pytest.approx(watts)} if source == "msr" else {}

    read_two_seconds_later(9_000.0)
    assert read_two_seconds_later(9_200.0) == shown(100.0)
    asleep[0] += 600.0
    assert read_two_seconds_later(None) == (None, {})
    assert read_two_seconds_later(150.0) == (None, {})
    assert read_two_seconds_later(350.0) == shown(100.0)


def test_the_time_slept_is_what_the_boot_clock_runs_ahead(monkeypatch):
    clocks = {tick.time.CLOCK_BOOTTIME: 130.0, tick.time.CLOCK_MONOTONIC: 100.0}
    monkeypatch.setattr(tick.time, "clock_gettime", clocks.__getitem__)
    assert tick.asleep_seconds() == 30.0


def test_power_is_available_from_either_source():
    assert ticker(watts=95.0).power_available()
    assert ticker(msr=FakeMsr(True)).power_available()
    assert not ticker().power_available()


def test_the_msr_is_read_on_each_core_s_first_cpu():
    topo = CPUTopology()
    topo.cores = {
        0: PhysicalCore(core_id=0, ccd=0, ccx=None, logical_cpus=(0, 16)),
        1: PhysicalCore(core_id=1, ccd=0, ccx=None, logical_cpus=(1, 17)),
        2: PhysicalCore(core_id=2, ccd=0, ccx=None, logical_cpus=()),
    }
    assert tick.first_cpus(topo) == [0, 1]
    assert tick.first_cpus(None) == []


def test_closing_the_ticker_closes_the_msr():
    msr = FakeMsr(True)
    t = ticker(msr=msr)
    t.close()
    assert msr.closed

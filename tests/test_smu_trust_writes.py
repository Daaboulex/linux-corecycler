"""Trust mode: on firmware whose CO read answers garbage, a CO write the SMU accepts is taken as applied."""

from __future__ import annotations

import json
import logging
import threading
from unittest.mock import MagicMock

import pytest

from corecycler.smu.commands import CPUGeneration, get_commands
from corecycler.smu.driver import RyzenSMU, SMUResponse, reapplying

STRIX_HALO = get_commands(CPUGeneration.ZEN5_STRIX_HALO)
STRIX_POINT = get_commands(CPUGeneration.ZEN5_STRIX_POINT)
GRANITE_RIDGE = get_commands(CPUGeneration.ZEN5_GRANITE_RIDGE)
STRIX_HALO_READ = 525


class _Mailbox:
    """Every CO read answers ``read``, as Strix Halo answers 525 on every core (issue #25); a set answers ``accept``."""

    def __init__(self, smu: RyzenSMU, commands, *, read: int = STRIX_HALO_READ) -> None:
        self.commands = commands
        self.read = read
        self.accept = True
        self.reads = 0
        self.sets: list[tuple[int, int]] = []
        smu._send_command = self.send
        smu._send_rsmu_command = self.send
        smu.check_writable = lambda: (True, "OK")
        smu.check_smn_readable = lambda: (True, "OK")
        smu.read_smn = lambda address: 0

    def send(self, cmd, args=(0,) * 6):
        if cmd == self.commands.get_co_cmd:
            self.reads += 1
            return SMUResponse(success=True, args=(self.read,) + (0,) * 5, raw=b"")
        low = args[0] & 0xFFFF
        self.sets.append((cmd, low - 0x10000 if low >= 0x8000 else low))
        return SMUResponse(success=self.accept, args=(0,) * 6, raw=b"")

    def per_core_sets(self) -> list[int]:
        return [value for cmd, value in self.sets if cmd == self.commands.set_co_cmd]


def _topo(cores: int = 16) -> MagicMock:
    topo = MagicMock()
    topo.cores = {core: MagicMock(ccd=core // 8) for core in range(cores)}
    return topo


@pytest.fixture
def shadow(tmp_path):
    return tmp_path / "data" / "co_shadow.json"


def _smu(shadow, commands=STRIX_HALO, *, trust=True, cores=16, read=STRIX_HALO_READ):
    smu = RyzenSMU(commands, MagicMock(), trust_writes=trust, shadow_path=shadow)
    box = _Mailbox(smu, commands, read=read)
    smu.set_topology(_topo(cores))
    return smu, box


def test_an_accepted_write_is_read_back_from_the_shadow_without_a_co_read(shadow):
    smu, box = _smu(shadow)
    assert smu.get_co_offset(3) == 0
    assert smu.set_co_offset(3, -15) is True
    assert smu.get_co_offset(3) == -15
    assert smu.get_all_co_offsets(16) == {core: -15 if core == 3 else 0 for core in range(16)}
    assert box.per_core_sets() == [-15]
    assert box.reads == 0


def test_a_refused_write_is_false_and_the_core_keeps_its_last_accepted_value(shadow):
    smu, box = _smu(shadow)
    assert smu.set_co_offset(3, -10) is True
    box.accept = False
    assert smu.set_co_offset(3, -20) is False
    assert smu.get_co_offset(3) == -10


def test_trust_mode_keeps_the_range_check_and_the_core_map_refusal(shadow):
    smu, box = _smu(shadow)
    with pytest.raises(ValueError):
        smu.set_co_offset(0, -51)
    smu._ccd_slot_error = "core map broken"
    assert smu.set_co_offset(0, -5) is False
    assert smu.get_co_offset(0) is None
    assert box.sets == []


def test_set_all_co_records_every_known_core_and_a_reset_records_zero(shadow):
    smu, box = _smu(shadow)
    assert smu.set_all_co(-15) is True
    assert smu.get_all_co_offsets(16) == dict.fromkeys(range(16), -15)
    assert smu.reset_all_co() is True
    assert smu.get_all_co_offsets(16) == dict.fromkeys(range(16), 0)
    assert box.sets == [(STRIX_HALO.set_all_co_cmd, -15), (STRIX_HALO.set_all_co_cmd, 0)]
    assert box.reads == 0


def test_a_refused_set_all_co_records_nothing(shadow):
    smu, box = _smu(shadow)
    box.accept = False
    assert smu.set_all_co(-15) is False
    assert smu.get_all_co_offsets(16) == dict.fromkeys(range(16), 0)


def test_set_all_co_without_a_topology_is_refused_since_no_core_could_be_recorded(shadow):
    smu = RyzenSMU(STRIX_HALO, MagicMock(), trust_writes=True, shadow_path=shadow)
    box = _Mailbox(smu, STRIX_HALO)
    assert smu.set_all_co(-15) is False
    assert box.sets == []


def test_without_trust_mode_the_garbage_read_back_fails_every_write_and_no_shadow_is_kept(shadow):
    smu, box = _smu(shadow, trust=False)
    assert smu.set_co_offset(0, -15) is False
    assert smu.set_all_co(-15) is False
    assert smu.get_co_offset(0) == STRIX_HALO_READ
    assert box.reads == 3
    assert not shadow.exists()


def test_trust_mode_skips_the_strix_point_read_check_that_otherwise_refuses_every_co_write(shadow):
    """The check refuses an out-of-range read (PR #21: 600); trust mode never reads CO, so it has nothing to check."""
    strict, strict_box = _smu(shadow, STRIX_POINT, trust=False, read=600)
    assert "returned 600, outside -50..10" in strict.core_map_error
    assert strict.set_co_offset(1, -5) is False
    assert (strict_box.reads, strict_box.sets) == (1, [])

    trusted, box = _smu(shadow, STRIX_POINT, read=600)
    assert trusted.core_map_error is None
    assert trusted.set_co_offset(1, -5) is True
    assert trusted.get_co_offset(1) == -5
    assert (box.reads, box.per_core_sets()) == (0, [-5])


def test_the_shadow_outlives_the_process_within_a_boot(shadow, machine):
    smu, _ = _smu(shadow)
    smu.set_co_offset(2, -8)
    assert json.loads(shadow.read_text()) == {"boot_id": machine.boot_id, "offsets": {"2": -8}}
    again, box = _smu(shadow)
    assert again.get_co_offset(2) == -8
    assert box.reads == 0


def test_a_shadow_from_another_boot_is_ignored_and_nothing_is_re_applied(shadow, machine):
    smu, _ = _smu(shadow)
    smu.set_co_offset(2, -8)
    machine.reboot(clean=True)
    after, box = _smu(shadow)
    assert after.get_co_offset(2) == 0
    assert after.reapply_shadow() is True
    assert box.sets == []


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '{"offsets": {"2": -8}}',
        '{"boot_id": "BOOT", "offsets": []}',
        '{"boot_id": "BOOT", "offsets": {"two": -8}}',
        '{"boot_id": "BOOT", "offsets": {"2": -80}}',
    ],
)
def test_an_unusable_shadow_starts_empty_and_says_so(shadow, machine, caplog, content):
    shadow.parent.mkdir(parents=True)
    shadow.write_text(content.replace("BOOT", machine.boot_id))
    with caplog.at_level(logging.WARNING):
        smu, box = _smu(shadow)
    assert "unusable" in caplog.text
    assert smu.get_co_offset(2) == 0
    assert smu.reapply_shadow() is True
    assert box.sets == []


def test_a_shadow_that_cannot_be_saved_still_reports_the_accepted_write(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("")
    smu, _ = _smu(blocker / "co_shadow.json")
    with caplog.at_level(logging.WARNING):
        assert smu.set_co_offset(1, -5) is True
    assert "CO shadow not saved" in caplog.text
    assert smu.get_co_offset(1) == -5


def test_reapply_sends_every_non_zero_value_again_without_a_read(shadow):
    smu, box = _smu(shadow)
    for core, value in ((1, -10), (2, 0), (3, -5)):
        smu.set_co_offset(core, value)
    box.sets.clear()
    assert smu.reapply_shadow() is True
    assert box.per_core_sets() == [-10, -5]
    assert box.reads == 0


def test_a_refused_reapply_is_false_and_keeps_the_values(shadow):
    smu, box = _smu(shadow)
    smu.set_co_offset(1, -10)
    box.accept = False
    assert smu.reapply_shadow() is False
    assert smu.get_co_offset(1) == -10


def test_reapply_refuses_a_core_the_discovered_map_does_not_hold(shadow, caplog):
    smu, _ = _smu(shadow, GRANITE_RIDGE, cores=16)
    smu.set_co_offset(9, -10)
    smaller, box = _smu(shadow, GRANITE_RIDGE, cores=8)
    with caplog.at_level(logging.WARNING):
        assert smaller.reapply_shadow() is False
    assert "CO re-apply refused for core 9" in caplog.text
    assert box.sets == []


class _Reapplied:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.done = threading.Event()

    def reapply_shadow(self) -> bool:
        answer = self.answers.pop(0)
        if not self.answers:
            self.done.set()
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_reapplying_sends_the_shadow_on_its_timer_until_the_block_ends_and_logs_what_went_wrong(caplog):
    smu = _Reapplied(RuntimeError("mailbox gone"), False, True)
    with caplog.at_level(logging.WARNING), reapplying(smu, 0.001):
        assert smu.done.wait(5)
    assert "co-reapply" not in {thread.name for thread in threading.enumerate()}
    assert "CO re-apply failed" in caplog.text
    assert "the SMU refused a write" in caplog.text


def test_reapplying_every_zero_seconds_starts_nothing():
    with reapplying(None, 0):
        assert "co-reapply" not in {thread.name for thread in threading.enumerate()}

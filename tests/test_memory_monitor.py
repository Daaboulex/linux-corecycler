"""Tests for the DIMM/memory monitoring module."""

from __future__ import annotations

import errno
import os
import struct
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from corecycler.gui.style import theme
from corecycler.monitor.memory import (
    SPD_DRAM_TYPE_DDR5,
    SPD_NO_EEPROM,
    SPD_NOT_DDR5,
    SPD_UNREADABLE,
    SPD5118Reader,
    SPDTimingData,
    decode_spd_timings,
    parse_dmidecode_output,
    spd_crc16,
)
from corecycler.smu.pmtable import PMTableData, compute_fclk_uclk_ratio
from tests._sensors import a_tick

SAMPLE_DMIDECODE = """\
# dmidecode 3.6
Handle 0x003D, DMI type 17, 92 bytes
Memory Device
\tTotal Width: 80 bits
\tData Width: 64 bits
\tSize: 32 GB
\tForm Factor: DIMM
\tLocator: DIMM 0
\tBank Locator: P0 CHANNEL A
\tType: DDR5
\tSpeed: 6000 MT/s
\tManufacturer: G Skill Intl
\tSerial Number: 00000000
\tAsset Tag: Not Specified
\tPart Number: TEST-DIMM-GENERIC
\tRank: 2
\tConfigured Memory Speed: 6000 MT/s
\tMinimum Voltage: 1.1 V
\tMaximum Voltage: 1.1 V
\tConfigured Voltage: 1.1 V

Handle 0x003E, DMI type 17, 92 bytes
Memory Device
\tTotal Width: 80 bits
\tData Width: 64 bits
\tSize: 32 GB
\tForm Factor: DIMM
\tLocator: DIMM 1
\tBank Locator: P0 CHANNEL A
\tType: DDR5
\tSpeed: 6000 MT/s
\tManufacturer: G Skill Intl
\tSerial Number: 00000001
\tPart Number: TEST-DIMM-GENERIC
\tRank: 2
\tConfigured Memory Speed: 6000 MT/s
\tMinimum Voltage: 1.1 V
\tMaximum Voltage: 1.1 V
\tConfigured Voltage: 1.1 V
"""


class TestParseDmidecode:
    def test_parses_two_dimms(self):
        dimms = parse_dmidecode_output(SAMPLE_DMIDECODE)
        assert len(dimms) == 2

    def test_dimm_fields(self):
        dimms = parse_dmidecode_output(SAMPLE_DMIDECODE)
        d = dimms[0]
        assert d.size_gb == 32
        assert d.mem_type == "DDR5"
        assert d.speed_mt == 6000
        assert d.manufacturer == "G Skill Intl"
        assert d.part_number == "TEST-DIMM-GENERIC"
        assert d.rank == 2
        assert d.locator == "DIMM 0"
        assert d.configured_voltage == 1.1

    def test_empty_output(self):
        assert parse_dmidecode_output("") == []

    def test_no_memory_devices(self):
        assert parse_dmidecode_output("# dmidecode 3.6\nBIOS Information\n") == []

    def test_dimm_with_mb_size(self):
        """DIMMs reported in MB should still be parsed (rounded up to GB)."""
        text = SAMPLE_DMIDECODE.replace("32 GB", "512 MB")
        dimms = parse_dmidecode_output(text)
        assert len(dimms) == 2
        assert dimms[0].size_gb == 1

    def test_dimm_with_gib_format(self):
        """dmidecode 3.7+ uses GiB instead of GB."""
        text = SAMPLE_DMIDECODE.replace("32 GB", "16 GiB")
        dimms = parse_dmidecode_output(text)
        assert len(dimms) == 2
        assert dimms[0].size_gb == 16


class TestSPD5118Reader:
    def test_finds_spd5118_devices(self, tmp_path):
        hwmon0 = tmp_path / "hwmon0"
        hwmon0.mkdir()
        (hwmon0 / "name").write_text("spd5118\n")
        (hwmon0 / "temp1_input").write_text("42500\n")

        reader = SPD5118Reader(hwmon_base=tmp_path)
        temps = reader.read_temperatures()
        assert len(temps) == 1
        assert abs(temps[0] - 42.5) < 0.01

    def test_no_spd5118_returns_empty(self, tmp_path):
        reader = SPD5118Reader(hwmon_base=tmp_path)
        assert reader.read_temperatures() == []


class TestFCLKUCLKRatio:
    def test_ratio_1_to_1(self):
        assert compute_fclk_uclk_ratio(2000.0, 2000.0) == (1, 1)

    def test_ratio_1_to_2(self):
        assert compute_fclk_uclk_ratio(1000.0, 2000.0) == (1, 2)

    def test_zero_fclk_returns_none(self):
        assert compute_fclk_uclk_ratio(0.0, 2000.0) is None

    def test_zero_uclk_returns_none(self):
        assert compute_fclk_uclk_ratio(2000.0, 0.0) is None

    def test_negative_returns_none(self):
        assert compute_fclk_uclk_ratio(-100.0, 2000.0) is None

    def test_arbitrary_ratio(self):
        assert compute_fclk_uclk_ratio(2000.0, 5000.0) == (2, 5)

    def test_ratio_with_rounding(self):
        assert compute_fclk_uclk_ratio(2000.0, 2000.1) == (1, 1)

    def test_ratio_with_rounding_1_to_2(self):
        assert compute_fclk_uclk_ratio(1800.0, 3600.0) == (1, 2)


class TestPMTableDataMemoryFields:
    def test_defaults_memory_fields(self):
        data = PMTableData()
        assert data.fclk_mhz == 0.0
        assert data.uclk_mhz == 0.0
        assert data.mclk_mhz == 0.0
        assert data.vddcr_soc_v == 0.0
        assert data.vdd_mem_v == 0.0
        assert data.pm_table_version == 0
        assert data.is_calibrated is False

    def test_calibrated_data_fields(self):
        data = PMTableData(
            fclk_mhz=2000.0,
            uclk_mhz=2000.0,
            mclk_mhz=3000.0,
            vddcr_soc_v=1.25,
            vdd_mem_v=1.395,
            pm_table_version=0x620205,
            is_calibrated=True,
        )
        assert data.fclk_mhz == 2000.0
        assert data.is_calibrated is True
        ratio = compute_fclk_uclk_ratio(data.fclk_mhz, data.uclk_mhz)
        assert ratio == (1, 1)


class _MockGroupBox:
    """Lightweight mock of QGroupBox for headless testing."""

    def __init__(self, title: str = "") -> None:
        self._title = title

    def setTitle(self, t: str) -> None:
        self._title = t

    def title(self) -> str:
        return self._title


_pyside6_real = hasattr(__import__("sys").modules.get("PySide6", None), "__path__")
_needs_pyside6 = pytest.mark.skipif(not _pyside6_real, reason="GUI tests require real PySide6")


def _make_headless_tab():
    """Only what the clock, voltage and SPD updates touch of a MemoryTab: its labels and those methods."""
    import types

    from PySide6.QtWidgets import QApplication, QLabel

    from corecycler.gui.memory_tab import MemoryTab

    tab = types.SimpleNamespace(app=QApplication.instance() or QApplication([]))
    tab._fclk_label = QLabel("FCLK: --")
    tab._uclk_label = QLabel("UCLK: --")
    tab._mclk_label = QLabel("MCLK: --")
    tab._ratio_label = QLabel("FCLK:UCLK --")
    tab._vdd_label = QLabel("VDD: --")
    tab._vddq_label = QLabel("VDDQ: --")
    tab._cal_label = QLabel("")
    tab._pm_available = True
    tab._spd_reader = MagicMock()
    tab._spd_reader.is_available.return_value = False
    tab._spd_unavailable_label = QLabel("")
    tab._spd_group = _MockGroupBox("SPD Timings (DDR5)")
    tab._update_clock_labels = types.MethodType(MemoryTab._update_clock_labels, tab)
    tab._update_voltage_labels = types.MethodType(MemoryTab._update_voltage_labels, tab)
    tab._show_uncalibrated = types.MethodType(MemoryTab._show_uncalibrated, tab)
    tab._set_clocks_unavailable = types.MethodType(MemoryTab._set_clocks_unavailable, tab)
    tab.on_tick = types.MethodType(MemoryTab.on_tick, tab)
    tab._update_temperatures = types.MethodType(MemoryTab._update_temperatures, tab)
    tab._update_spd_labels = types.MethodType(MemoryTab._update_spd_labels, tab)
    tab._temp_labels = []
    return tab


@_needs_pyside6
class TestMemoryTabBehavior:
    def test_update_clock_labels_calibrated_1_to_1(self):
        tab = _make_headless_tab()
        pm_data = PMTableData(
            fclk_mhz=2000.0,
            uclk_mhz=2000.0,
            mclk_mhz=3000.0,
            vddcr_soc_v=1.25,
            vdd_mem_v=1.395,
            pm_table_version=0x620205,
            is_calibrated=True,
        )
        tab._update_clock_labels(pm_data)
        assert "2000" in tab._fclk_label.text()
        assert "2000" in tab._uclk_label.text()
        assert "3000" in tab._mclk_label.text()
        assert "1:1" in tab._ratio_label.text()
        assert theme.COLOR_PASS in tab._ratio_label.styleSheet()

    def test_update_clock_labels_1_to_2_ratio(self):
        tab = _make_headless_tab()
        pm_data = PMTableData(
            fclk_mhz=1800.0,
            uclk_mhz=3600.0,
            mclk_mhz=3600.0,
            is_calibrated=True,
        )
        tab._update_clock_labels(pm_data)
        assert "1:2" in tab._ratio_label.text()
        assert theme.COLOR_WARN_SOFT in tab._ratio_label.styleSheet()

    def test_show_uncalibrated_sets_dashes_and_label(self):
        tab = _make_headless_tab()
        pm_data = PMTableData(
            pm_table_version=0x99999999,
            is_calibrated=False,
            raw_floats=[0.0] * 100,
        )
        tab._show_uncalibrated(pm_data)
        assert "--" in tab._fclk_label.text()
        assert "--" in tab._uclk_label.text()
        assert "--" in tab._mclk_label.text()
        assert "--" in tab._vdd_label.text()
        assert "Uncalibrated" in tab._cal_label.text()
        assert "100 floats" in tab._cal_label.text()
        assert theme.COLOR_MUTED in tab._fclk_label.styleSheet()

    def test_set_clocks_unavailable_greys_out(self):
        tab = _make_headless_tab()
        tab._set_clocks_unavailable()
        assert "--" in tab._fclk_label.text()
        assert "--" in tab._uclk_label.text()
        assert "--" in tab._mclk_label.text()
        assert "--" in tab._ratio_label.text()
        assert theme.COLOR_MUTED in tab._fclk_label.styleSheet()
        assert theme.COLOR_MUTED in tab._ratio_label.styleSheet()
        assert tab._cal_label.text() == ""

    def test_a_tick_calibrated_path(self):
        """Calibrated PM data updates clock labels with MHz values."""
        tab = _make_headless_tab()
        pm_data = PMTableData(
            fclk_mhz=2000.0,
            uclk_mhz=2000.0,
            mclk_mhz=3000.0,
            vddcr_soc_v=1.25,
            vdd_mem_v=1.395,
            pm_table_version=0x620205,
            is_calibrated=True,
            offsets_verified=True,
        )
        tab.on_tick(a_tick(pm=pm_data))
        assert "2000" in tab._fclk_label.text()
        assert "Verified" in tab._cal_label.text()

    def test_a_tick_community_sourced_path(self):
        """Calibrated-but-unverified PM data renders values but labels them honestly."""
        tab = _make_headless_tab()
        pm_data = PMTableData(
            fclk_mhz=2000.0,
            uclk_mhz=2400.0,
            mclk_mhz=2400.0,
            vddcr_soc_v=1.10,
            pm_table_version=0x540104,
            is_calibrated=True,
            offsets_verified=False,
        )
        tab.on_tick(a_tick(pm=pm_data))
        assert "2000" in tab._fclk_label.text()
        assert "community-sourced" in tab._cal_label.text()
        assert "Verified" not in tab._cal_label.text()

    def test_a_tick_uncalibrated_path(self):
        """Uncalibrated PM data shows dashes and uncalibrated label."""
        tab = _make_headless_tab()
        pm_data = PMTableData(
            pm_table_version=0x99999999,
            is_calibrated=False,
            raw_floats=[0.0] * 50,
        )
        tab.on_tick(a_tick(pm=pm_data))
        assert "--" in tab._fclk_label.text()
        assert "Uncalibrated" in tab._cal_label.text()

    def test_a_tick_none_read_greys_out(self):
        """None from pm_reader.read() greys out all labels."""
        tab = _make_headless_tab()
        tab.on_tick(a_tick(pm=None))
        assert "--" in tab._fclk_label.text()
        assert theme.COLOR_MUTED in tab._fclk_label.styleSheet()
        assert tab._cal_label.text() == ""

    def test_a_tick_recovery_after_failure(self):
        """Labels recover after a failed read followed by a successful read."""
        tab = _make_headless_tab()
        tab.on_tick(a_tick(pm=None))
        assert "--" in tab._fclk_label.text()
        pm_data = PMTableData(
            fclk_mhz=2000.0,
            uclk_mhz=2000.0,
            mclk_mhz=3000.0,
            vdd_mem_v=1.395,
            pm_table_version=0x620205,
            is_calibrated=True,
            offsets_verified=True,
        )
        tab.on_tick(a_tick(pm=pm_data))
        assert "2000" in tab._fclk_label.text()
        assert "Verified" in tab._cal_label.text()


SPD_DRAM_TYPE_DDR4 = 0x0C
SPD_TIMING_OFFSETS = {
    "tck_ps": 20,
    "tcl_ps": 30,
    "trcd_ps": 32,
    "trp_ps": 34,
    "tras_ps": 36,
    "trc_ps": 38,
    "twr_ps": 40,
    "trfc1_ns": 42,
    "trfc2_ns": 44,
    "trfcsb_ns": 46,
}


DDR5_4800 = {
    "tck_ps": 416,
    "tcl_ps": 16666,
    "trcd_ps": 16666,
    "trp_ps": 16666,
    "tras_ps": 32000,
    "trc_ps": 48666,
    "twr_ps": 30000,
    "trfc1_ns": 295,
    "trfc2_ns": 160,
    "trfcsb_ns": 130,
}


def _spd(dram_type: int = SPD_DRAM_TYPE_DDR5, **timings: int) -> bytes:
    """A 48-byte DDR5-4800 SPD with each named timing replaced at its JEDEC DDR5 byte offset."""
    data = bytearray(48)
    data[2] = dram_type
    for name, value in {**DDR5_4800, **timings}.items():
        struct.pack_into("<H", data, SPD_TIMING_OFFSETS[name], value)
    return bytes(data)


def _make_ddr5_4800_eeprom() -> bytes:
    return _spd()


def _checked(base: bytes) -> bytes:
    """The image padded to 512 bytes with the CRC of its first 510 stored low byte first."""
    body = base.ljust(510, b"\x00")
    return body + spd_crc16(body).to_bytes(2, "little")


class TestSPDTimingDecode:
    def test_primary_timings_ddr5_4800(self):
        """DDR5-4800 EEPROM returns correct primary timings in clock cycles."""
        eeprom = _make_ddr5_4800_eeprom()
        result = decode_spd_timings(eeprom)
        assert isinstance(result, SPDTimingData)
        assert result.tCL == 40
        assert result.tRCD == 40
        assert result.tRP == 40
        assert result.tRAS == 77
        assert result.tRC == 117

    def test_secondary_timings_ddr5_4800(self):
        """DDR5-4800 EEPROM returns correct secondary timings."""
        eeprom = _make_ddr5_4800_eeprom()
        result = decode_spd_timings(eeprom)
        assert isinstance(result, SPDTimingData)
        assert result.tRFC1_ns == 295
        assert result.tRFCsb_ns == 130
        assert result.tWR_ns == 30.0

    def test_freq_mt_ddr5_4800(self):
        """DDR5-4800 tCK_ps=416 yields freq_mt=4800."""
        eeprom = _make_ddr5_4800_eeprom()
        result = decode_spd_timings(eeprom)
        assert isinstance(result, SPDTimingData)
        assert result.freq_mt == 4800

    @pytest.mark.req("T23.memory.decode")
    def test_an_image_that_is_not_ddr5_says_so(self):
        assert decode_spd_timings(_spd(SPD_DRAM_TYPE_DDR4)) == SPD_NOT_DDR5

    @pytest.mark.req("T23.memory.decode")
    def test_an_image_one_byte_short_of_the_base_timings_says_how_many_bytes_were_read(self):
        assert decode_spd_timings(_spd()[:47]) == "47 of 48 bytes read"
        assert isinstance(decode_spd_timings(_spd()[:48]), SPDTimingData)

    @pytest.mark.req("T23.memory.decode")
    @pytest.mark.parametrize(
        ("field", "named"),
        [
            ("tck_ps", "tCK"),
            ("tcl_ps", "tAA"),
            ("trcd_ps", "tRCD"),
            ("trp_ps", "tRP"),
            ("tras_ps", "tRAS"),
            ("trc_ps", "tRC"),
            ("twr_ps", "tWR"),
            ("trfc1_ns", "tRFC1"),
            ("trfcsb_ns", "tRFCsb"),
        ],
    )
    def test_a_base_timing_that_reads_zero_is_named_instead_of_shown(self, field, named):
        assert decode_spd_timings(_spd(**{field: 0})) == f"{named} reads 0"

    @pytest.mark.req("T23.memory.decode")
    def test_the_first_zero_in_byte_order_is_the_one_named_and_a_timing_not_shown_may_be_zero(self):
        assert decode_spd_timings(_spd(trc_ps=0, trp_ps=0)) == "tRP reads 0"
        assert isinstance(decode_spd_timings(_spd(trfc2_ns=0)), SPDTimingData)

    @pytest.mark.req("T23.memory.decode")
    def test_the_checksum_is_the_xmodem_crc16(self):
        assert spd_crc16(b"123456789") == 0x31C3
        assert spd_crc16(b"") == 0

    @pytest.mark.req("T23.memory.decode")
    def test_an_image_that_holds_the_crc_of_its_first_510_bytes_low_byte_first_checks_ok(self):
        image = _checked(_spd())
        assert (len(image), decode_spd_timings(image).checksum) == (512, "ok")
        assert decode_spd_timings(image + bytes(512)).checksum == "ok"
        swapped = image[:510] + image[511:512] + image[510:511]
        assert decode_spd_timings(swapped).checksum == "mismatch"

    @pytest.mark.req("T23.memory.decode")
    @pytest.mark.parametrize("flipped", [0, 100, 509, 510, 511])
    def test_one_changed_byte_is_a_mismatch_that_keeps_the_timings_shown(self, flipped):
        image = bytearray(_checked(_spd()))
        image[flipped] ^= 0x40
        found = decode_spd_timings(bytes(image))
        assert (found.checksum, found.tCL, found.freq_mt) == ("mismatch", 40, 4800)

    @pytest.mark.req("T23.memory.decode")
    @pytest.mark.parametrize("length", [48, 128, 511])
    def test_an_image_too_short_to_hold_its_crc_is_not_checked(self, length):
        assert decode_spd_timings(_checked(_spd())[:length]).checksum == "not checked"

    @pytest.mark.parametrize(("tcl_ps", "clocks"), [(15250, 32), (14750, 30)])
    def test_tcl_rounds_up_to_an_even_clock_count(self, tcl_ps, clocks):
        assert decode_spd_timings(_spd(tck_ps=500, tcl_ps=tcl_ps)).tCL == clocks

    def test_a_timing_under_30_ps_past_a_clock_rounds_down_and_one_30_ps_past_rounds_up(self):
        for raw, clocks in ((16 * 416, 16), (16 * 416 + 29, 16), (16 * 416 + 30, 17)):
            assert decode_spd_timings(_spd(tck_ps=416, trcd_ps=raw)).tRCD == clocks

    def test_the_source_address_is_passed_through(self):
        result = decode_spd_timings(_make_ddr5_4800_eeprom(), source="0x52")
        assert isinstance(result, SPDTimingData)
        assert result.source == "0x52"


class TestSPDModules:
    def _sensor(self, tmp_path, name: str, device: str, eeprom: bytes | None):
        hwmon = tmp_path / name
        hwmon.mkdir()
        (hwmon / "name").write_text("spd5118\n")
        (hwmon / "temp1_input").write_text("42500\n")
        i2c_dir = tmp_path / device
        i2c_dir.mkdir()
        if eeprom is not None:
            (i2c_dir / "eeprom").write_bytes(eeprom)
        os.symlink(str(i2c_dir), str(hwmon / "device"))
        return i2c_dir

    @pytest.mark.req("T23.memory.modules")
    def test_a_module_is_listed_by_its_address_with_its_base_timings(self, tmp_path):
        self._sensor(tmp_path, "hwmon0", "15-0050", _make_ddr5_4800_eeprom())
        ((address, found),) = SPD5118Reader(hwmon_base=tmp_path).spd_modules
        assert isinstance(found, SPDTimingData)
        assert (address, found.source, found.tCL, found.freq_mt) == ("0x50", "0x50", 40, 4800)

    @pytest.mark.req("T23.memory.modules")
    def test_every_module_is_listed_in_address_order_and_an_unread_one_says_why(self, tmp_path):
        self._sensor(tmp_path, "hwmon9", "15-0053", _spd(SPD_DRAM_TYPE_DDR4))
        self._sensor(tmp_path, "hwmon4", "15-0051", None)
        (self._sensor(tmp_path, "hwmon7", "15-0052", None) / "eeprom").mkdir()
        self._sensor(tmp_path, "hwmon12", "15-0050", _make_ddr5_4800_eeprom())
        modules = SPD5118Reader(hwmon_base=tmp_path).spd_modules
        assert [address for address, _ in modules] == ["0x50", "0x51", "0x52", "0x53"]
        assert modules[0][1].freq_mt == 4800
        unreadable = f"{SPD_UNREADABLE}: {os.strerror(errno.EISDIR)}"
        assert [found for _, found in modules[1:]] == [SPD_NO_EEPROM, unreadable, SPD_NOT_DDR5]

    def test_a_sensor_whose_device_cannot_be_named_is_listed_under_its_hwmon_name(self, tmp_path):
        hwmon0 = tmp_path / "hwmon0"
        hwmon0.mkdir()
        (hwmon0 / "name").write_text("spd5118\n")
        (hwmon0 / "temp1_input").write_text("42500\n")
        assert SPD5118Reader(hwmon_base=tmp_path).spd_modules == [("hwmon0", SPD_NO_EEPROM)]

    def test_no_sensor_lists_no_module(self, tmp_path):
        assert SPD5118Reader(hwmon_base=tmp_path).spd_modules == []

    def test_the_eeproms_are_read_once(self, tmp_path):
        i2c_dir = self._sensor(tmp_path, "hwmon0", "15-0050", _make_ddr5_4800_eeprom())
        reader = SPD5118Reader(hwmon_base=tmp_path)
        first = reader.spd_modules
        (i2c_dir / "eeprom").unlink()
        assert reader.spd_modules is first
        assert isinstance(first[0][1], SPDTimingData)


@_needs_pyside6
class TestSPDRow:
    def test_a_read_module_shows_its_speed_its_clocks_and_its_nanoseconds(self):
        from corecycler.gui.memory_tab import SPD_COLUMNS, _spd_row

        spd = SPDTimingData(
            tCK_ps=416,
            freq_mt=4800,
            tCL=40,
            tRCD=39,
            tRP=38,
            tRAS=77,
            tRC=117,
            tWR_ns=30.0,
            tRFC1_ns=295,
            tRFCsb_ns=130,
            source="0x50",
            checksum="mismatch",
        )
        assert dict(zip(SPD_COLUMNS, _spd_row("0x50", spd), strict=True)) == {
            "DIMM": "0x50",
            "Speed": "4800 MT/s",
            "tCL": "40",
            "tRCD": "39",
            "tRP": "38",
            "tRAS": "77",
            "tRC": "117",
            "tRFC1": "295 ns",
            "tRFCsb": "130 ns",
            "tWR": "30 ns",
            "Checksum": "mismatch",
        }

    def test_an_unread_module_shows_its_address_and_why(self):
        from corecycler.gui.memory_tab import _spd_row

        assert _spd_row("0x51", SPD_NO_EEPROM) == ["0x51", "unread: no EEPROM exposed"]


@_needs_pyside6
class TestColumnResize:
    """Tests for DIMM table column resize constants."""

    def test_part_number_col_is_6(self):
        from corecycler.gui.memory_tab import PART_NUMBER_COL

        assert PART_NUMBER_COL == 6


class TestMemoryDriftEdges:
    def test_empty_slot_skipped(self):
        """A DMI type 17 block with no installed module is skipped."""
        text = "Handle 0x0001, DMI type 17, 92 bytes\nMemory Device\n\tSize: No Module Installed\n\tLocator: DIMM 2\n"
        assert parse_dmidecode_output(text) == []

    def test_read_dimm_info_tool_absent_returns_empty(self):
        from corecycler.monitor.memory import read_dimm_info

        with patch("corecycler.monitor.memory.subprocess.run", side_effect=FileNotFoundError):
            assert read_dimm_info() == ([], "dmidecode is not installed")

    def test_spd_scan_missing_hwmon_base(self, tmp_path):
        reader = SPD5118Reader(hwmon_base=tmp_path / "nonexistent")
        assert reader.is_available() is False

    def test_spd_scan_name_read_oserror_skips(self, tmp_path):
        """A hwmon 'name' that raises on read (a directory) is skipped, not fatal."""
        dev = tmp_path / "hwmon" / "hwmon0"
        dev.mkdir(parents=True)
        (dev / "name").mkdir()
        reader = SPD5118Reader(hwmon_base=tmp_path / "hwmon")
        assert reader.is_available() is False

    def test_spd_eeprom_resolve_oserror_tolerated(self, tmp_path):
        dev = tmp_path / "hwmon" / "hwmon0"
        dev.mkdir(parents=True)
        (dev / "name").write_text("spd5118\n")
        (dev / "device").mkdir()
        with patch("pathlib.Path.resolve", side_effect=OSError):
            reader = SPD5118Reader(hwmon_base=tmp_path / "hwmon")
        assert (reader.is_available(), reader.spd_modules) == (True, [("hwmon0", SPD_NO_EEPROM)])

    def test_an_eeprom_that_fails_its_read_is_listed_as_unreadable(self, tmp_path):
        dev = tmp_path / "hwmon" / "hwmon0"
        dev.mkdir(parents=True)
        (dev / "name").write_text("spd5118\n")
        reader = SPD5118Reader(hwmon_base=tmp_path / "hwmon")
        bad = MagicMock()
        bad.read_bytes.side_effect = PermissionError(errno.EACCES, "Permission denied")
        reader._eeproms = [bad]
        assert reader.spd_modules == [("hwmon0", f"{SPD_UNREADABLE}: Permission denied")]

    @pytest.mark.req("T23.memory.facts")
    def test_each_sensor_is_named_and_ordered_by_its_spd_address_not_its_hwmon_name(self, tmp_path):
        for name, device, raw in (("hwmon10", "15-0052", "28750\n"), ("hwmon8", "15-0050", "28500\n")):
            dev = tmp_path / "hwmon" / name
            dev.mkdir(parents=True)
            (dev / "name").write_text("spd5118\n")
            (dev / "temp1_input").write_text(raw)
            (tmp_path / device).mkdir()
            os.symlink(str(tmp_path / device), str(dev / "device"))
        reader = SPD5118Reader(hwmon_base=tmp_path / "hwmon")
        assert (reader.addresses, reader.read_temperatures()) == (["0x50", "0x52"], [28.5, 28.75])

    @pytest.mark.req("T22.memory.dimms")
    def test_an_unreadable_dimm_sensor_keeps_its_place_as_none(self, tmp_path):
        for name, raw in (("hwmon10", "garbage\n"), ("hwmon2", "39000\n")):
            dev = tmp_path / name
            dev.mkdir()
            (dev / "name").write_text("spd5118\n")
            (dev / "temp1_input").write_text(raw)
        assert SPD5118Reader(hwmon_base=tmp_path).read_temperatures() == [None, 39.0]

    def test_read_temperatures_garbage_value_skipped(self, tmp_path):
        dev = tmp_path / "hwmon" / "hwmon0"
        dev.mkdir(parents=True)
        (dev / "name").write_text("spd5118\n")
        (dev / "temp1_input").write_text("not-a-number\n")
        reader = SPD5118Reader(hwmon_base=tmp_path / "hwmon")
        assert reader.read_temperatures() == [None]


class TestDimmInfoReader:
    """dmidecode is optional and privileged: absent, slow, or refusing to run,
    it must degrade to an empty inventory that says why -- and a non-zero exit
    still gets parsed, because some systems return 1 while printing usable output."""

    def _run(self, monkeypatch, **result):
        import subprocess as sp

        from corecycler.monitor import memory as mem

        monkeypatch.setattr(sp, "run", lambda *_a, **_kw: SimpleNamespace(**result))
        return mem.read_dimm_info()

    def test_a_dmidecode_exiting_non_zero_is_still_parsed(self, monkeypatch):
        sample = "Handle 0x0001, DMI type 17, 92 bytes\nMemory Device\n\tSize: 32 GB\n\tLocator: DIMM 0\n\tType: DDR5\n"
        dimms, why = self._run(monkeypatch, returncode=1, stdout=sample, stderr="Permission denied")
        assert (len(dimms), dimms[0].size_gb, why) == (1, 32, "")

    @pytest.mark.req("T23.memory.facts")
    @pytest.mark.parametrize(
        ("returncode", "stderr", "why"),
        [
            (
                1,
                "/sys/firmware/dmi/tables/smbios_entry_point: Permission denied\n/dev/mem: Permission denied\n",
                "dmidecode exited 1: /sys/firmware/dmi/tables/smbios_entry_point: Permission denied",
            ),
            (2, "\n", "dmidecode exited 2"),
            (0, "", "dmidecode listed no DIMMs"),
            (
                0,
                "/sys/firmware/dmi/tables/smbios_entry_point: Permission denied\n",
                "dmidecode listed no DIMMs: /sys/firmware/dmi/tables/smbios_entry_point: Permission denied",
            ),
        ],
    )
    def test_no_dimm_listed_says_what_dmidecode_said(self, monkeypatch, returncode, stderr, why):
        stdout = "# dmidecode 3.7\nScanning /dev/mem for entry point.\n"
        assert self._run(monkeypatch, returncode=returncode, stdout=stdout, stderr=stderr) == ([], why)

    @pytest.mark.req("T23.memory.facts")
    @pytest.mark.parametrize(
        ("raised", "why"),
        [
            (subprocess.TimeoutExpired("dmidecode", 5), "dmidecode did not answer in 5 s"),
            (PermissionError("denied"), "dmidecode could not run: denied"),
        ],
    )
    def test_a_dmidecode_that_cannot_answer_says_why(self, monkeypatch, raised, why):
        from corecycler.monitor import memory as mem

        def _fails(*_a, **_kw):
            raise raised

        monkeypatch.setattr(subprocess, "run", _fails)
        assert mem.read_dimm_info() == ([], why)

    def test_an_absent_dmidecode_is_an_empty_inventory(self, monkeypatch):
        import subprocess as sp

        from corecycler.monitor import memory as mem

        def _missing(*_a, **_kw):
            raise FileNotFoundError("dmidecode")

        monkeypatch.setattr(sp, "run", _missing)
        assert mem.read_dimm_info() == ([], "dmidecode is not installed")

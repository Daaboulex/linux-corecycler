"""DIMM and memory monitoring — dmidecode + SPD5118 hwmon.

The DDR5 SPD offsets and checksum follow JESD400-5 as memtest86+ (system/spd.c) and illumos libjedec (spd_ddr5.h)
implement it: a CRC16 with polynomial 0x1021 and start value 0 over bytes 0 to 509, stored low byte first at 510.
"""

from __future__ import annotations

import re
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path

from corecycler.config import tools

HWMON_BASE = Path("/sys/class/hwmon")


@dataclass(frozen=True, slots=True)
class DIMMInfo:
    """Information about a single DIMM from dmidecode."""

    locator: str = ""
    bank_locator: str = ""
    size_gb: int = 0
    mem_type: str = ""
    speed_mt: int = 0
    configured_speed_mt: int = 0
    manufacturer: str = ""
    part_number: str = ""
    serial_number: str = ""
    rank: int = 0
    form_factor: str = ""
    configured_voltage: float = 0.0
    min_voltage: float = 0.0
    max_voltage: float = 0.0
    data_width: int = 0
    total_width: int = 0


DDR5_ROUNDING_TOLERANCE_PS = 30
SPD_DRAM_TYPE_DDR5 = 0x12
SPD_BASE_BYTES = 48
SPD_BASE_TIMINGS = (
    ("tCK", 20),
    ("tAA", 30),
    ("tRCD", 32),
    ("tRP", 34),
    ("tRAS", 36),
    ("tRC", 38),
    ("tWR", 40),
    ("tRFC1", 42),
    ("tRFCsb", 46),
)
SPD_NOT_DDR5 = "not read as DDR5"
SPD_CRC_COVERS = 510
SPD_CHECKSUM_OK = "ok"
SPD_CHECKSUM_MISMATCH = "mismatch"
SPD_CHECKSUM_UNCHECKED = "not checked"


@dataclass(frozen=True, slots=True)
class SPDTimingData:
    """DDR5 timing parameters decoded from SPD EEPROM."""

    tCK_ps: int = 0
    freq_mt: int = 0
    tCL: int = 0
    tRCD: int = 0
    tRP: int = 0
    tRAS: int = 0
    tRC: int = 0
    tWR_ns: float = 0.0
    tRFC1_ns: int = 0
    tRFCsb_ns: int = 0
    source: str = ""
    checksum: str = SPD_CHECKSUM_UNCHECKED


def spd_crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def spd_checksum(data: bytes) -> str:
    """Whether a DDR5 SPD image holds the CRC of its first 510 bytes; an image too short to hold it is not checked."""
    if len(data) < SPD_CRC_COVERS + 2:
        return SPD_CHECKSUM_UNCHECKED
    stored = data[SPD_CRC_COVERS] | data[SPD_CRC_COVERS + 1] << 8
    return SPD_CHECKSUM_OK if spd_crc16(data[:SPD_CRC_COVERS]) == stored else SPD_CHECKSUM_MISMATCH


def decode_spd_timings(data: bytes, source: str = "") -> SPDTimingData | str:
    """DDR5 base timings from raw SPD bytes with the state of their checksum, or why they are not decoded."""
    if len(data) < SPD_BASE_BYTES:
        return f"{len(data)} of {SPD_BASE_BYTES} bytes read"
    if data[2] != SPD_DRAM_TYPE_DDR5:
        return SPD_NOT_DDR5
    raw = {name: struct.unpack_from("<H", data, offset)[0] for name, offset in SPD_BASE_TIMINGS}
    zero = next((name for name, value in raw.items() if value == 0), None)
    if zero is not None:
        return f"{zero} reads 0"

    tCK_ps = raw["tCK"]
    freq_mt = int((1.0 / tCK_ps * 2e6 + 50) / 100) * 100

    def _ps_to_ck(ps_val: int) -> int:
        return (ps_val + tCK_ps - DDR5_ROUNDING_TOLERANCE_PS) // tCK_ps

    tCL = _ps_to_ck(raw["tAA"])  # equivalent-mutant(revert hunk): read at its offset once more, it is the same number
    tCL += tCL % 2
    tRCD = _ps_to_ck(raw["tRCD"])
    tRP = _ps_to_ck(raw["tRP"])
    tRAS = _ps_to_ck(raw["tRAS"])
    tRC = _ps_to_ck(raw["tRC"])
    tWR_ns = raw["tWR"] / 1000.0
    tRFC1_ns = raw["tRFC1"]
    tRFCsb_ns = raw["tRFCsb"]

    return SPDTimingData(
        tCK_ps=tCK_ps,
        freq_mt=freq_mt,
        tCL=tCL,
        tRCD=tRCD,
        tRP=tRP,
        tRAS=tRAS,
        tRC=tRC,
        tWR_ns=tWR_ns,
        tRFC1_ns=tRFC1_ns,
        tRFCsb_ns=tRFCsb_ns,
        source=source,
        checksum=spd_checksum(data),
    )


def parse_dmidecode_output(text: str) -> list[DIMMInfo]:
    """Parse dmidecode -t memory output into DIMMInfo list."""
    dimms: list[DIMMInfo] = []
    blocks = re.split(r"Handle 0x[\dA-Fa-f]+, DMI type 17", text)

    for block in blocks[1:]:
        fields: dict[str, str] = {}
        for line in block.splitlines():
            line = line.strip()
            if ":" in line:
                key, _, val = line.partition(":")
                fields[key.strip()] = val.strip()

        size_str = fields.get("Size", "")
        size_gb = 0
        size_mb = 0
        size_num = re.match(r"(\d+)\s*(GiB|GB|MiB|MB)", size_str)
        if size_num:
            val = int(size_num.group(1))
            unit = size_num.group(2)
            if unit in ("GB", "GiB"):
                size_gb = val
            elif unit in ("MB", "MiB"):
                size_mb = val
                size_gb = (val + 1023) // 1024

        if size_gb == 0 and size_mb == 0:
            continue

        speed = 0
        speed_str = fields.get("Speed", "")
        m = re.match(r"(\d+)", speed_str)
        if m:
            speed = int(m.group(1))

        conf_speed = 0
        conf_speed_str = fields.get("Configured Memory Speed", "")
        m = re.match(r"(\d+)", conf_speed_str)
        if m:
            conf_speed = int(m.group(1))

        rank = 0
        rank_str = fields.get("Rank", "")
        if rank_str.isdigit():
            rank = int(rank_str)

        def _parse_voltage(s: str) -> float:
            m = re.match(r"([\d.]+)", s)
            return float(m.group(1)) if m else 0.0

        dimms.append(
            DIMMInfo(
                locator=fields.get("Locator", ""),
                bank_locator=fields.get("Bank Locator", ""),
                size_gb=size_gb,
                mem_type=fields.get("Type", ""),
                speed_mt=speed,
                configured_speed_mt=conf_speed,
                manufacturer=fields.get("Manufacturer", ""),
                part_number=fields.get("Part Number", "").strip(),
                serial_number=fields.get("Serial Number", ""),
                rank=rank,
                form_factor=fields.get("Form Factor", ""),
                configured_voltage=_parse_voltage(fields.get("Configured Voltage", "")),
                min_voltage=_parse_voltage(fields.get("Minimum Voltage", "")),
                max_voltage=_parse_voltage(fields.get("Maximum Voltage", "")),
                data_width=int(m.group(1)) if (m := re.match(r"(\d+)", fields.get("Data Width", ""))) else 0,
                total_width=int(m.group(1)) if (m := re.match(r"(\d+)", fields.get("Total Width", ""))) else 0,
            )
        )

    return dimms


DMIDECODE_TIMEOUT_S = 5


def read_dimm_info() -> tuple[list[DIMMInfo], str]:
    """The DIMMs dmidecode lists, parsed even when it exits non-zero, and when it lists none, why."""
    try:
        result = subprocess.run(
            [tools.command_name("dmidecode"), "-t", "memory"],
            capture_output=True,
            text=True,
            timeout=DMIDECODE_TIMEOUT_S,
        )
    except FileNotFoundError:
        return [], "dmidecode is not installed"
    except subprocess.TimeoutExpired:
        return [], f"dmidecode did not answer in {DMIDECODE_TIMEOUT_S} s"
    except OSError as e:
        return [], f"dmidecode could not run: {e}"
    dimms = parse_dmidecode_output(result.stdout)
    if dimms:
        return dimms, ""
    said = next((line.strip() for line in result.stderr.splitlines() if line.strip()), "")
    if result.returncode != 0:
        return [], f"dmidecode exited {result.returncode}" + (f": {said}" if said else "")
    return [], "dmidecode listed no DIMMs" + (f": {said}" if said else "")


SPD5118_RANGE_C = (-40.0, 125.0)


def _spd_address(hwmon_dir: Path) -> str:
    """The SPD hub's i2c address, 0x50 for the device 15-0050, or the hwmon name when the device cannot be read."""
    try:
        return f"0x{int((hwmon_dir / 'device').resolve().name.partition('-')[2], 16):02x}"
    except OSError, ValueError:
        return hwmon_dir.name


def _spd_temperature(path: Path) -> float | None:
    try:
        temp_c = int(path.read_text().strip()) / 1000.0
    except ValueError, OSError:
        return None
    low, high = SPD5118_RANGE_C
    return temp_c if low <= temp_c <= high else None


SPD_NO_EEPROM = "no EEPROM exposed"
SPD_UNREADABLE = "EEPROM not readable"


def _spd_eeprom(hwmon_dir: Path) -> Path | None:
    try:
        eeprom = (hwmon_dir / "device").resolve() / "eeprom"
    except OSError:
        return None
    return eeprom if eeprom.exists() else None


def _base_timings(address: str, eeprom: Path | None) -> SPDTimingData | str:
    if eeprom is None:
        return SPD_NO_EEPROM
    try:
        data = eeprom.read_bytes()
    except OSError as error:
        return f"{SPD_UNREADABLE}: {error.strerror}"
    return decode_spd_timings(data, source=address)


class SPD5118Reader:
    """Read DDR5 DIMM temperatures from SPD5118 hwmon devices."""

    def __init__(self, hwmon_base: Path = HWMON_BASE) -> None:
        self._devices: list[Path] = []
        self.addresses: list[str] = []
        self._eeproms: list[Path | None] = []
        self._spd_modules: list[tuple[str, SPDTimingData | str]] | None = None
        self._scan(hwmon_base)

    def _scan(self, hwmon_base: Path) -> None:
        if not hwmon_base.exists():
            return
        found = []
        for hwmon_dir in hwmon_base.iterdir():
            try:
                name = (hwmon_dir / "name").read_text().strip()
            except OSError:
                continue
            if name == "spd5118":
                found.append((_spd_address(hwmon_dir), hwmon_dir))
        for address, hwmon_dir in sorted(found):
            self._devices.append(hwmon_dir)
            self.addresses.append(address)
            self._eeproms.append(_spd_eeprom(hwmon_dir))

    @property
    def spd_modules(self) -> list[tuple[str, SPDTimingData | str]]:
        """Each SPD5118 device in address order with its DDR5 base timings, or why they are unread. Read once."""
        if self._spd_modules is None:
            self._spd_modules = [
                (address, _base_timings(address, eeprom))
                for address, eeprom in zip(
                    self.addresses,
                    self._eeproms,
                    strict=True,  # equivalent-mutant: each address is kept with its EEPROM
                )
            ]
        return self._spd_modules

    def is_available(self) -> bool:
        return len(self._devices) > 0

    def read_temperatures(self) -> list[float | None]:
        """One reading per SPD5118 device, in device order (Celsius); None where it could not be read."""
        return [_spd_temperature(dev / "temp1_input") for dev in self._devices]

"""What the tool knows about each CPU it names and how it knows it; docs/cpus.md is this table rendered."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from corecycler.smu.commands import CPUGeneration


class What(Enum):
    CO_RANGE = "CO range"
    CO_READ = "CO read"
    CO_WRITE = "CO write"
    CORE_MAP = "Core map"
    PBO_LIMITS = "PBO limits"
    BOOST_LIMIT = "Boost limit"
    SHAPER = "Curve Shaper"
    TJMAX = "Tjmax"


class Known(Enum):
    MEASURED = "measured"
    REPORTED = "reported"
    SOURCE = "from a source"


KNOWN_MEANS = {
    Known.MEASURED: "seen on real hardware by a maintainer, with the CPU model named",
    Known.REPORTED: "one user's report, with its issue or pull request",
    Known.SOURCE: "taken from a named outside source, not yet seen on hardware here",
}
NOT_RECORDED = "not recorded"


@dataclass(frozen=True, slots=True)
class Fact:
    what: What
    known: Known
    basis: str


@dataclass(frozen=True, slots=True, init=False)
class Cpu:
    name: str
    generation: CPUGeneration
    examples: tuple[str, ...]
    notes: str
    facts: tuple[Fact, ...]

    def __init__(self, name: str, generation: CPUGeneration, examples: tuple[str, ...], notes: str, *facts: Fact):
        for field, value in (
            ("name", name),
            ("generation", generation),
            ("examples", examples),
            ("notes", notes),
            ("facts", facts),
        ):
            object.__setattr__(self, field, value)


CPUS: tuple[Cpu, ...] = (
    Cpu(
        "Zen 1 / Zen+",
        CPUGeneration.ZEN2_MATISSE,
        ("1800X", "2700X"),
        "No CO -- PBO limits and scalar only (Matisse SMU fallback)",
    ),
    Cpu(
        "Zen 2 (Matisse)",
        CPUGeneration.ZEN2_MATISSE,
        ("3600X", "3700X", "3900X", "3950X"),
        "No CO -- PBO limits and scalar only",
    ),
    Cpu(
        "Zen 2 (Castle Peak)",
        CPUGeneration.ZEN2_CASTLE_PEAK,
        ("3960X", "3970X", "3990X"),
        "Threadripper, no CO",
    ),
    Cpu(
        "Zen 3 (Vermeer)",
        CPUGeneration.ZEN3_VERMEER,
        ("5600X", "5800X", "5900X", "5950X"),
        "Full CO support",
        Fact(
            What.CORE_MAP,
            Known.REPORTED,
            "issue #11: a 5600X whose BIOS renumbers core ids; PR #23: a 5600X with CCD 0 fused off",
        ),
    ),
    Cpu(
        "Zen 3 (Chagall)",
        CPUGeneration.ZEN3_CHAGALL,
        ("TR PRO 5965WX", "5995WX"),
        "Threadripper PRO 5000, Vermeer SMU commands (model 0x08)",
    ),
    Cpu(
        "Zen 3 (Cezanne)",
        CPUGeneration.ZEN3_CEZANNE,
        ("5600G", "5700G"),
        "APU command set (set 0x54/0x55, get 0xC3 taking the bare slot)",
        Fact(
            What.CO_READ,
            Known.SOURCE,
            "ZenStates-Core APUSettings1 and GetPsmMarginSingleCore: read over RSMU by bare slot",
        ),
    ),
    Cpu(
        "Zen 3 (Rembrandt)",
        CPUGeneration.ZEN3_REMBRANDT,
        ("6800U", "6900HX"),
        "APU, Phoenix-class CO commands (set 0x4B/0x4C, get 0x2F)",
    ),
    Cpu(
        "Zen 3D (Warhol)",
        CPUGeneration.ZEN3D_WARHOL,
        ("5800X3D",),
        "V-Cache; be conservative (>-25 risky)",
    ),
    Cpu(
        "Zen 4 (Raphael)",
        CPUGeneration.ZEN4_RAPHAEL,
        ("7600X", "7700X", "7900X", "7950X"),
        "Extended negative range",
    ),
    Cpu(
        "Zen 4 X3D (Raphael)",
        CPUGeneration.ZEN4_RAPHAEL,
        ("7800X3D", "7900X3D", "7950X3D"),
        "V-Cache; same commands as Raphael",
    ),
    Cpu(
        "Zen 4 (Phoenix)",
        CPUGeneration.ZEN4_PHOENIX,
        ("7840U", "7840HS", "8845HS"),
        "APU (0x74/0x75, classic 8-core CCX; set 0x4B/0x4C, get 0xE1)",
    ),
    Cpu(
        "Zen 4 (Phoenix2/HP2)",
        CPUGeneration.ZEN4_PHOENIX2,
        ("7540U", "8500G", "Ryzen 5 220"),
        "Heterogeneous 2+4c CCX (0x78/0x7C); Phoenix commands, no per-core slot map",
    ),
    Cpu(
        "Zen 4 (Dragon Range)",
        CPUGeneration.ZEN4_DRAGON_RANGE,
        ("7945HX", "7845HX"),
        "Mobile, same silicon as Raphael",
    ),
    Cpu(
        "Zen 4 (Storm Peak)",
        CPUGeneration.ZEN4_STORM_PEAK,
        ("7980X", "7970X TR"),
        "Threadripper PRO",
    ),
    Cpu(
        "Zen 5 (Granite Ridge)",
        CPUGeneration.ZEN5_GRANITE_RIDGE,
        ("9600X", "9700X", "9900X", "9950X"),
        "Widest negative CO range",
        Fact(
            What.SHAPER,
            Known.SOURCE,
            "ZenStates-Core commit ae877b6: RSMU 0x84 reads the five bands, RSMU 0xA6 sets one",
        ),
    ),
    Cpu(
        "Zen 5 X3D (Granite Ridge)",
        CPUGeneration.ZEN5_GRANITE_RIDGE,
        ("9800X3D", "9900X3D", "9950X3D"),
        "V-Cache; same commands as Granite Ridge",
        Fact(
            What.SHAPER,
            Known.MEASURED,
            (
                "a 9950X3D: a write reads back, one write moves the voltage of both CCDs, a reboot brings the BIOS "
                "values back"
            ),
        ),
    ),
    Cpu(
        "Zen 5 (Strix Point)",
        CPUGeneration.ZEN5_STRIX_POINT,
        ("Ryzen AI 9 HX 370",),
        (
            "Heterogeneous 4+8c, two CCX (set 0x4B/0x4C, get 0xAF); per-core index space publicly unresolved, "
            "all-core validated"
        ),
        Fact(
            What.CO_READ,
            Known.REPORTED,
            "PR #21: an HX 370 on BIOS FA608WV.309 answers 600 to every read, so per-core CO is refused there",
        ),
    ),
    Cpu(
        "Zen 5 (Krackan Point)",
        CPUGeneration.ZEN5_STRIX_POINT,
        ("Ryzen AI 7 350", "AI 5 330"),
        "Heterogeneous 4+4c / 1+3c (models 0x60/0x68); Strix commands",
    ),
    Cpu(
        "Zen 5 (Strix Halo)",
        CPUGeneration.ZEN5_STRIX_HALO,
        ("Ryzen AI Max",),
        "Classic 8-core CCDs, Strix commands; CO tuning unverified on this die",
        Fact(
            What.CO_READ,
            Known.REPORTED,
            (
                "issue #25: a Ryzen AI Max+ 395 on SMU firmware 10.100.2.0 answers 525 to every read, so per-core CO "
                "is refused there"
            ),
        ),
        Fact(What.CO_WRITE, Known.REPORTED, "issue #25: writes were accepted and could not be read back"),
    ),
    Cpu(
        "Zen 5 (Shimada Peak)",
        CPUGeneration.ZEN5_SHIMADA_PEAK,
        ("TR 9980X", "PRO 9995WX"),
        "Model 0x08 (dump B00F81); different SMU addresses (`get_co=0xA3`)",
        Fact(
            What.CORE_MAP,
            Known.SOURCE,
            "ZenStates-Core marks the fuse address uncertain, so harvested parts get no per-core CO",
        ),
    ),
)


def known(generation: CPUGeneration) -> tuple[Fact, ...]:
    """Every recorded fact of the rows that share the generation, in the order written."""
    return tuple(fact for cpu in CPUS if cpu.generation is generation for fact in cpu.facts)


def known_text(generation: CPUGeneration) -> str:
    """How this CPU's values are known, one line a fact, for the tab to show."""
    lines = [f"{fact.what.value}: {fact.known.value}. {fact.basis}" for fact in known(generation)]
    return (
        "\n".join(lines) if lines else f"How these values are known is {NOT_RECORDED}. docs/cpus.md says how to report."
    )

"""docs/cpus.md is src/corecycler/smu/cpus.py and the command sets rendered; a page that differs fails."""

from __future__ import annotations

from pathlib import Path

import pytest

from corecycler.smu.commands import COMMAND_SETS, TJMAX_C, UNKNOWN_TJMAX_C, CPUGeneration, SMUCommandSet
from corecycler.smu.cpus import CPUS, KNOWN_MEANS, NOT_RECORDED, Known, What, known, known_text

DOC = Path(__file__).parent.parent / "docs" / "cpus.md"
ABSENT = "--"


def columns(commands: SMUCommandSet) -> tuple[str, str, str, str, str]:
    low, high = commands.co_range
    read_box = commands.get_co_mailbox or commands.mailbox
    box = commands.mailbox.upper()
    limits = commands.set_ppt_cmd and commands.set_tdc_cmd and commands.set_edc_cmd
    return (
        f"{low} to +{high}" if commands.has_co else ABSENT,
        box if read_box == commands.mailbox else f"{box} set, {read_box.upper()} get",
        "PPT/TDC/EDC" if limits else ABSENT,
        "Read/Write" if commands.set_boost_limit_cmd is not None else "Read only",
        "Read/Write" if commands.set_curve_shaper_cmd is not None else ABSENT,
    )


def rendered() -> str:
    lines = [
        "<!-- markdownlint-disable MD013 -->",
        "",
        "# CPUs",
        "",
        "What the tool knows about each CPU and how it knows it. tests/test_cpus_doc.py keeps this page equal to",
        "src/corecycler/smu/cpus.py and the command sets in src/corecycler/smu/commands.py.",
        "",
        "## Support",
        "",
        "| Generation | Example CPUs | CO range | SMU mailbox | PBO limits | Boost limit | Curve Shaper | Notes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for cpu in CPUS:
        cells = (cpu.name, ", ".join(cpu.examples), *columns(COMMAND_SETS[cpu.generation]), cpu.notes)
        lines.append(f"| {' | '.join(cells)} |")
    lines += ["", "## How each fact is known", "", "A fact is one of:", ""]
    lines += [f"- {kind.value}: {means}" for kind, means in KNOWN_MEANS.items()]
    lines += [
        f"- {NOT_RECORDED}: in the code, origin not written down",
        "",
        f"Every fact not listed under a CPU is {NOT_RECORDED}. To add or correct one, open an issue with the CPU",
        "model, the BIOS and SMU firmware version and what the tool showed; it goes into src/corecycler/smu/cpus.py.",
    ]
    for cpu in CPUS:
        if cpu.facts:
            lines += ["", f"### {cpu.name}", ""]
            lines += [f"- {fact.what.value}: {fact.known.value}. {fact.basis}" for fact in cpu.facts]
    lines += [
        "",
        "## Temperature maximum (Tjmax)",
        "",
        "The tuner stops a test above the limit set for a session, or the model's Tjmax when that is lower, and",
        f"holds a model not named here to {UNKNOWN_TJMAX_C:.0f} C, the lowest one known. The Configuration tab offers",
        "a named model no limit above its Tjmax and tells it; a model not named here keeps the whole range.",
        "",
        "| Tjmax | Models |",
        "|---|---|",
    ]
    for degrees in sorted(set(TJMAX_C.values()), reverse=True):
        models = ", ".join(model for model, value in TJMAX_C.items() if value == degrees)
        lines.append(f"| {degrees:.0f} C | {models} |")
    return "\n".join(lines) + "\n"


@pytest.mark.req("DOC.cpus")
def test_the_cpus_page_is_the_fact_file_and_the_command_sets_rendered():
    assert DOC.read_text() == rendered(), "docs/cpus.md differs from the fact file; write rendered() into it"


@pytest.mark.req("DOC.cpus")
def test_every_generation_the_tool_has_commands_for_has_a_row_and_no_row_names_another():
    assert {cpu.generation for cpu in CPUS} == set(COMMAND_SETS)
    names = [cpu.name for cpu in CPUS]
    assert len(set(names)) == len(names)


@pytest.mark.req("DOC.cpus")
def test_every_recorded_fact_says_what_it_rests_on_once_a_row():
    for cpu in CPUS:
        assert all(fact.basis.strip() and not fact.basis.endswith(".") for fact in cpu.facts), cpu.name
        assert len({fact.what for fact in cpu.facts}) == len(cpu.facts), cpu.name
    assert set(KNOWN_MEANS) == set(Known)


@pytest.mark.req("DOC.cpus")
def test_the_facts_of_a_generation_are_those_of_every_row_that_shares_it_in_the_order_written():
    shaper = [(fact.what, fact.known) for fact in known(CPUGeneration.ZEN5_GRANITE_RIDGE)]
    assert shaper == [(What.SHAPER, Known.SOURCE), (What.SHAPER, Known.MEASURED)]
    assert known(CPUGeneration.ZEN2_CASTLE_PEAK) == ()


@pytest.mark.req("DOC.cpus")
def test_the_text_for_the_tab_is_one_line_a_fact_or_says_that_nothing_is_recorded():
    halo = known_text(CPUGeneration.ZEN5_STRIX_HALO).splitlines()
    assert halo[0].startswith("CO read: reported. issue #25: a Ryzen AI Max+ 395")
    assert halo[1] == "CO write: reported. issue #25: writes were accepted and could not be read back"
    assert len(halo) == 2
    assert known_text(CPUGeneration.ZEN2_CASTLE_PEAK) == (
        f"How these values are known is {NOT_RECORDED}. docs/cpus.md says how to report."
    )

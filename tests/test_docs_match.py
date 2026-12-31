"""What a doc shows of the project exists: its commands, the flags it gives them, its files and its links."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from corecycler import cli, main
from corecycler.config.settings import AppSettings
from corecycler.tuner import live_hw

ROOT = Path(__file__).parent.parent
KEPT_OUT_OF_THE_PACKAGE_SOURCE = ("AGENTS.md", "CONTRIBUTING.md", "CHANGELOG.md", "SECURITY.md")
IN_THE_PACKAGE_BUILD = not (ROOT / "flake.nix").exists()
DOCS = (
    *sorted((ROOT / "docs").glob("*.md")),
    ROOT / "README.md",
    *(() if IN_THE_PACKAGE_BUILD else (ROOT / "CONTRIBUTING.md",)),
)
FENCE = re.compile(r"^```.*?$(.*?)^```", re.MULTILINE | re.DOTALL)
SPAN = re.compile(r"`([^`\n]+)`")
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
HEADING = re.compile(r"^#+\s+(.*?)\s*$", re.MULTILINE)
FLAG = re.compile(r"--[a-z][a-z0-9-]*")
REPO_FILE = re.compile(r"^(?:src|tests|scripts|docs|nix)/[\w./-]+\.\w+")
TAKEN_FLAGS = frozenset(
    FLAG.findall(cli.USAGE + inspect.getsource(main.main))
    + re.findall(r'add_argument\("(--[a-z0-9-]+)"', inspect.getsource(live_hw))
)


def shown(doc: Path) -> list[str]:
    """Every piece of code a doc shows: its inline spans and the lines of its fenced blocks."""
    text = doc.read_text()
    fenced = [line.strip() for block in FENCE.findall(text) for line in block.splitlines()]
    return [*fenced, *SPAN.findall(FENCE.sub("", text))]


def invocations(doc: Path) -> list[list[str]]:
    return [
        words for words in (piece.removeprefix("sudo ").split() for piece in shown(doc)) if words[:1] == ["corecycler"]
    ]


def anchors(doc: Path) -> set[str]:
    """The anchors GitHub gives a doc's headings."""
    titles = HEADING.findall(FENCE.sub("", doc.read_text()))
    return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in titles}


@pytest.mark.req("DOC.match")
@pytest.mark.parametrize("doc", DOCS, ids=lambda doc: doc.name)
def test_every_command_a_doc_shows_is_one_the_command_line_has(doc):
    named = {words[1] for words in invocations(doc) if len(words) > 1 and words[1].islower() and words[1][0].isalpha()}
    assert named <= set(cli.COMMANDS), sorted(named - set(cli.COMMANDS))


@pytest.mark.req("DOC.match")
@pytest.mark.parametrize("doc", DOCS, ids=lambda doc: doc.name)
def test_every_flag_a_doc_gives_a_command_is_one_the_command_line_takes(doc):
    given = {flag for words in invocations(doc) for word in words for flag in FLAG.findall(word)}
    assert given <= TAKEN_FLAGS, sorted(given - TAKEN_FLAGS)


@pytest.mark.req("DOC.match")
@pytest.mark.parametrize("doc", DOCS, ids=lambda doc: doc.name)
def test_every_file_of_the_project_a_doc_names_exists(doc):
    named = {found.group(0) for piece in shown(doc) if (found := REPO_FILE.match(piece))}
    missing = sorted(name for name in named if not (ROOT / name).exists())
    assert not missing, missing


@pytest.mark.req("DOC.match")
@pytest.mark.parametrize("doc", DOCS, ids=lambda doc: doc.name)
def test_every_link_from_a_doc_to_a_file_of_the_project_lands(doc):
    broken = []
    for target in LINK.findall(FENCE.sub("", doc.read_text())):
        if re.match(r"[a-z]+:", target):
            continue
        path, _, anchor = target.partition("#")
        there = (doc.parent / path).resolve() if path else doc
        if IN_THE_PACKAGE_BUILD and there.name in KEPT_OUT_OF_THE_PACKAGE_SOURCE:
            continue
        if not there.exists() or (anchor and there.suffix == ".md" and anchor not in anchors(there)):
            broken.append(target)
    assert not broken, broken


@pytest.mark.req("DOC.match")
def test_the_age_at_which_a_doc_says_stress_tests_are_deleted_is_the_setting_s_default():
    told = " ".join((ROOT / "docs" / "usage.md").read_text().split())
    assert f"started more than {AppSettings().history_retention_days} days ago" in told
    assert "`history_retention_days` in `~/.config/corecycler/settings.json`" in told


@pytest.mark.req("DOC.match")
def test_the_check_reads_what_the_docs_show(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text(
        "# One Title, here\n\nRun `corecycler tune --cores 0,1` or `sudo corecycler nothing --never`.\n\n"
        "```bash\ncorecycler resume SESSION_ID --take-back\nchgrp corecycler smu_args\n```\n\n"
        "See `src/corecycler/cli.py` and [there](doc.md#one-title-here).\n"
    )
    assert invocations(doc) == [
        ["corecycler", "resume", "SESSION_ID", "--take-back"],
        ["corecycler", "tune", "--cores", "0,1"],
        ["corecycler", "nothing", "--never"],
    ]
    assert anchors(doc) == {"one-title-here"}
    assert "src/corecycler/cli.py" in shown(doc)
    assert {"--take-back", "--cores", "--set", "--interrupted", "--acknowledge"} <= TAKEN_FLAGS
    assert "--help" in TAKEN_FLAGS
    assert "--never" not in TAKEN_FLAGS

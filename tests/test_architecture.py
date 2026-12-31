from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("scope", ROOT / "scripts" / "scope.py")
scope = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = scope
_spec.loader.exec_module(scope)

RINGS = {"logic": ["pkg.pure"], "host": ["pkg.host"], "readers": ["pkg.read"], "shell": ["pkg.ui"]}


def test_every_module_keeps_to_its_ring_and_reaches_the_machine_only_where_the_table_allows():
    assert scope.problems(scope.read(ROOT / "src" / "corecycler"), scope.table(ROOT / "pyproject.toml")) == []


def package(tmp_path, files):
    root = tmp_path / "pkg"
    rings = {f"{ring}/__init__.py": "" for ring in ("pure", "host", "read", "ui")}
    for name, source in {"__init__.py": "", **rings, **files}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / "__init__.py").touch()
        path.write_text(source)
    return scope.read(root)


@pytest.mark.parametrize(
    ("files", "found"),
    [
        ({"pure/a.py": "import subprocess\n"}, ["pkg.pure.a (logic) uses subprocess"]),
        ({"pure/a.py": "import os\n\n\ndef f(pid):\n    os.kill(pid, 9)\n"}, ["pkg.pure.a (logic) uses os.kill"]),
        (
            {"read/a.py": "import shutil\n\n\ndef f(p):\n    shutil.rmtree(p)\n"},
            ["pkg.read.a (readers) uses shutil.rmtree"],
        ),
        ({"read/a.py": "from PySide6.QtDBus import QDBusConnection\n"}, ["pkg.read.a (readers) uses PySide6.QtDBus"]),
        ({"ui/a.py": "SMU = '/sys/kernel/ryzen_smu_drv'\n"}, ["pkg.ui.a (shell) names /sys/kernel/ryzen_smu_drv"]),
        ({"pure/a.py": "from ..read import b\n", "read/b.py": ""}, ["pkg.pure.a (logic) imports pkg.read.b"]),
        ({"read/a.py": "from . import b\n", "read/b.py": "from pkg.pure import c\n", "pure/c.py": ""}, []),
        ({"read/b.py": "import pkg.ui.c\n", "ui/c.py": ""}, ["pkg.read.b (readers) imports pkg.ui.c"]),
        ({"host/a.py": "import subprocess\nRUN = '/run/user'\n"}, []),
        ({"new.py": "import sqlite3\n"}, ["pkg.new (logic) uses sqlite3"]),
        ({"pure/a.py": "from pathlib import Path\nP = Path('/proc')\n"}, ["pkg.pure.a (logic) names /proc"]),
        ({"pure/a.py": "TEXT = '/procedure'\n"}, []),
        ({"pure/a.py": "import ctypes.util\n"}, ["pkg.pure.a (logic) uses ctypes"]),
        ({"pure/a.py": "from os import kill\n"}, ["pkg.pure.a (logic) uses os.kill"]),
        ({"read/a.py": "from PySide6 import QtDBus\n"}, ["pkg.read.a (readers) uses PySide6.QtDBus"]),
        ({"pure/a.py": "import pkg.host.b\n", "host/b.py": ""}, ["pkg.pure.a (logic) imports pkg.host.b"]),
    ],
)
def test_a_module_that_reaches_past_its_ring_is_named(tmp_path, files, found):
    assert scope.problems(package(tmp_path, files), RINGS) == found


def test_an_allowed_reach_is_named_no_more_and_an_allowed_entry_no_longer_true_is_named(tmp_path):
    modules = package(tmp_path, {"pure/a.py": "import subprocess\n"})
    allowed = {**RINGS, "allowed": {"pkg.pure.a": ["uses subprocess"]}}
    assert scope.problems(modules, allowed) == []
    stale = {**RINGS, "allowed": {"pkg.pure.a": ["uses subprocess", "uses fcntl"], "pkg.gone": ["uses socket"]}}
    assert scope.problems(modules, stale) == [
        "pkg.gone: the allowed entry 'uses socket' is no longer true",
        "pkg.pure.a: the allowed entry 'uses fcntl' is no longer true",
    ]


@pytest.mark.parametrize(
    ("files", "name", "imports"),
    [
        (
            {"pure/a.py": "import os\nimport pkg.pure.b\nimport pkg.pure.a\n", "pure/b.py": ""},
            "pkg.pure.a",
            {"pkg.pure.b"},
        ),
        ({"read/a.py": "from . import b\n", "read/b.py": ""}, "pkg.read.a", {"pkg.read.b"}),
        ({"read/sub/a.py": "from .. import b\n", "read/b.py": ""}, "pkg.read.sub.a", {"pkg.read.b"}),
        ({"pure/sub/a.py": "from ...read.b import f\n", "read/b.py": ""}, "pkg.pure.sub.a", {"pkg.read.b"}),
        (
            {"pure/__init__.py": "from . import a\nfrom ..read import b\n", "pure/a.py": "", "read/b.py": ""},
            "pkg.pure",
            {"pkg.pure.a", "pkg.read.b"},
        ),
        ({"pure/a.py": "NAME = 'b'\n", "pure/b.py": ""}, "pkg.pure.a", set()),
    ],
)
def test_a_module_imports_the_modules_of_its_package_it_names_in_any_form_and_nothing_else(
    tmp_path, files, name, imports
):
    assert package(tmp_path, files)[name].imports == imports


def test_a_ring_entry_naming_a_folder_of_modules_without_an_init_names_modules(tmp_path):
    package(tmp_path, {"pure/a.py": ""})
    (tmp_path / "pkg" / "spaced").mkdir()
    (tmp_path / "pkg" / "spaced" / "b.py").write_text("")
    assert scope.problems(scope.read(tmp_path / "pkg"), {**RINGS, "host": ["pkg.host", "pkg.spaced"]}) == []


def test_modules_that_import_each_other_reach_each_other_once(tmp_path):
    modules = package(
        tmp_path,
        {"pure/a.py": "import pkg.pure.b\n", "pure/b.py": "import pkg.pure.a\n", "read/c.py": "import pkg.pure.b\n"},
    )
    assert scope.reaching(modules, "pkg.pure.a") == {"pkg.pure.b", "pkg.read.c"}


def test_a_ring_entry_that_names_no_module_is_named(tmp_path):
    modules = package(tmp_path, {"pure/a.py": ""})
    assert scope.problems(modules, {**RINGS, "host": ["pkg.host", "pkg.gone"]}) == [
        "the host entry pkg.gone names no module"
    ]


def test_a_package_naming_one_of_its_modules_in_a_string_imports_it(tmp_path):
    modules = package(
        tmp_path, {"read/__init__.py": "LOADED = ('b',)\n", "read/b.py": "", "ui/c.py": "import pkg.read\n"}
    )
    assert scope.reaching(modules, "pkg.read.b") == {"pkg.read", "pkg.ui.c"}


def test_a_module_sits_in_the_ring_of_the_longest_entry_it_falls_under_and_is_logic_otherwise():
    rings = {"logic": ["a.b"], "readers": ["a"], "shell": ["a.b.c"]}
    assert [scope.ring_of(name, rings) for name in ("a.x", "a.b.y", "a.b.c.z", "a.bc", "other")] == [
        "readers",
        "logic",
        "shell",
        "readers",
        "logic",
    ]


def test_the_scope_of_a_file_names_its_ring_reach_users_and_their_tests(tmp_path):
    src = tmp_path / "src" / "corecycler"
    for name, source in {
        "__init__.py": "",
        "smu/__init__.py": "",
        "smu/driver.py": "import fcntl\nBASE = '/sys/kernel/ryzen_smu_drv'\n",
        "ui.py": "from corecycler.smu import driver\n",
        "top.py": "import corecycler.ui\n",
    }.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(source)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_top.py").write_text("from corecycler import top\n")
    (tmp_path / "tests" / "test_other.py").write_text("import json\n")
    (tmp_path / "tests" / "_helper.py").write_text("import corecycler.ui\n")
    (tmp_path / "tests" / "test_helped.py").write_text("from tests._helper import thing\n")
    (tmp_path / "tests" / "conftest.py").write_text("import corecycler.top\n")
    (tmp_path / "pyproject.toml").write_text('[tool.corecycler.rings]\nreaders = ["corecycler.smu"]\n')
    assert scope.scope([src / "smu" / "driver.py", tmp_path / "README.md"], tmp_path).splitlines() == [
        "corecycler.smu.driver: readers",
        "  reaches: /sys/kernel/ryzen_smu_drv, fcntl",
        "  imported by: corecycler.top, corecycler.ui",
        "  tests: tests/test_helped.py, tests/test_top.py",
    ]


def test_a_test_reaches_through_every_test_module_it_imports_in_any_form_but_not_through_conftest(tmp_path):
    src = tmp_path / "src" / "corecycler"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    (src / "used.py").write_text("")
    tests = tmp_path / "tests"
    tests.mkdir()
    for name, source in {
        "test_rel.py": "from . import _first\n",
        "_first.py": "from ._second import thing\n",
        "_second.py": "import corecycler.used\nfrom . import _first\n",
        "test_base.py": "from tests.test_rel import helper\n",
        "test_conf.py": "from conftest import thing\n",
        "conftest.py": "import corecycler.used\n",
    }.items():
        (tests / name).write_text(source)
    (tmp_path / "pyproject.toml").write_text("[tool.corecycler.rings]\n")
    assert scope.scope([src / "used.py"], tmp_path).splitlines()[-1] == "  tests: tests/test_base.py, tests/test_rel.py"


def test_the_command_prints_the_scope_of_each_file_it_is_given(tmp_path, monkeypatch, capsys):
    src = tmp_path / "src" / "corecycler"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    (src / "lone.py").write_text("")
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text("[tool.corecycler.rings]\n")
    monkeypatch.setattr(scope, "REPO", tmp_path)
    monkeypatch.setattr(sys, "argv", ["scope.py", str(src / "lone.py")])
    scope.main()
    assert (
        capsys.readouterr().out
        == "corecycler.lone: logic\n  reaches: nothing outside\n  imported by: nothing\n  tests: none\n"
    )


def test_the_script_runs_its_command():
    ran = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "scope.py"), "--help"], capture_output=True, text=True, check=False
    )
    assert (ran.returncode, ran.stdout.count("The import graph of src/corecycler")) == (0, 1)

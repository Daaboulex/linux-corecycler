from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "mutate.py"
sys.path.insert(0, str(SCRIPT.parent))
_spec = importlib.util.spec_from_file_location("mutate", SCRIPT)
mutate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mutate
_spec.loader.exec_module(mutate)


@pytest.fixture(autouse=True)
def _runs_start_without_the_runner_s_folders(monkeypatch):
    for name in (mutate.fit.STACKS, mutate.fit.BUDGET, mutate.fit.RECORD):
        monkeypatch.delenv(name, raising=False)


def test_a_passing_selection_is_not_reported_as_failed_in_this_project_s_own_environment():
    assert mutate._failure(["tests/test_packaging.py"], 120) is None


def test_a_failing_selection_is_reported_with_pytest_s_own_reason(tmp_path):
    (tmp_path / "test_red.py").write_text("def test_red():\n    assert 1 == 2\n")
    failure = mutate._failure(["test_red.py"], 120, tmp_path)
    assert "assert 1 == 2" in failure


def test_the_copy_lets_a_test_binary_run_and_a_red_baseline_prints_why(monkeypatch, capsys):
    runnable = []

    def red(tests, timeout, root, extra=None, env=None, writable=()):
        probe = root / "probe"
        probe.write_text("#!/bin/sh\n")
        probe.chmod(0o755)
        runnable.append(os.access(probe, os.X_OK))
        return False, "E   assert 1 == 2"

    diff = "diff --git a/src/x.py b/src/x.py\n+++ b/src/x.py\n@@ -0,0 +1 @@\n+x = 1\n"
    monkeypatch.setattr(mutate, "_outcome", red)
    monkeypatch.setattr(mutate, "_git", lambda *args: diff if "src/" in args else "")
    monkeypatch.setattr(mutate, "_export", lambda commit, into: None)
    assert [mutate._diff_mode(None, ["tests/test_x.py"], 10) for _ in range(2)] == [2, 2]
    assert runnable == [True, True]
    out = capsys.readouterr().out
    assert out.count("E   assert 1 == 2\nBASELINE FAILED") == 2


def test_the_diff_mode_takes_each_python_hunk_that_adds_lines_with_the_lines_it_removed():
    diff = (
        "diff --git a/src/x.py b/src/x.py\n"
        "--- a/src/x.py\n"
        "+++ b/src/x.py\n"
        "@@ -3,0 +4,2 @@\n+a\n+b\n"
        "@@ -10,2 +12 @@ def f():\n-x\n--y\n+z\n"
        "@@ -20,3 +23,0 @@\n-p\n-q\n-r\n"
        "diff --git a/docs/x.md b/docs/x.md\n"
        "--- a/docs/x.md\n"
        "+++ b/docs/x.md\n"
        "@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/src/gone.py b/src/gone.py\n"
        "--- a/src/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n-a\n-b\n"
        "diff --git a/src/cut.py b/src/cut.py\n"
        "--- a/src/cut.py\n"
        "+++ b/src/cut.py\n"
        "@@ -4 +3,0 @@\n-a\n"
    )
    assert mutate.hunks(diff) == {"src/x.py": [mutate.Hunk(4, 2, ()), mutate.Hunk(12, 1, ("x", "-y"))]}


def test_a_line_filter_mutates_only_those_lines():
    source = "first = 1 < 2\nsecond = 3 < 4\n"
    assert mutate._count(source, {2}) == mutate._count("second = 3 < 4\n")
    assert mutate._count(source, set()) == 0
    assert mutate._count(source) == mutate._count(source, {1, 2})


def test_a_reviewed_equivalent_mutant_is_skipped_and_must_say_why():
    plain = "wait = 0\n"
    assert mutate._count("wait = 0  # equivalent-mutant: any delay defers to the event loop\n") == 0
    assert mutate._count(plain) == 1
    with pytest.raises(ValueError, match="line 1 marks an equivalent mutant without saying why"):
        mutate._count("wait = 0  # equivalent-mutant:\n")


@pytest.mark.parametrize(
    ("mark", "tried"),
    [
        ("", ["delete statement", "drop operand", "drop operand", "swap and/or", "swap comparison"]),
        ("  # equivalent-mutant: a is never b", []),
        (
            "  # equivalent-mutant(swap comparison): a is never b",
            ["delete statement", "drop operand", "drop operand", "swap and/or"],
        ),
        (
            "  # equivalent-mutant(swap comparison, swap and/or): a is never b",
            ["delete statement", "drop operand", "drop operand"],
        ),
    ],
)
def test_a_mark_that_names_operators_leaves_the_other_mutants_of_its_line_to_be_tried(mark, tried):
    assert sorted(mutant.operator for mutant in _built(f"def f(a, b):\n    return a > b and a{mark}\n")) == tried


def test_a_change_with_no_test_file_runs_the_tests_of_every_module_that_reaches_the_changed_one(tmp_path):
    package = tmp_path / "src" / "corecycler"
    for name, source in {
        "__init__.py": "",
        "tuner/__init__.py": "",
        "tuner/live.py": "",
        "tuner/live_hw.py": "from corecycler.tuner import live\n",
        "tuner/stages.py": "",
    }.items():
        (package / name).parent.mkdir(parents=True, exist_ok=True)
        (package / name).write_text(source)
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("from corecycler.tuner.live import LiveRig\n")
    (tests / "test_b.py").write_text("from corecycler.tuner import live, stages\n")
    (tests / "test_c.py").write_text("from corecycler.tuner.live_hw import main\n")
    (tests / "test_d.py").write_text("from corecycler.tuner import stages\n")
    (tests / "helper.py").write_text("import corecycler.tuner.live\n")
    changed = ["src/corecycler/tuner/live.py", "scripts/tool.py"]
    assert mutate.importers(changed, tests, package) == ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    assert mutate.importers(["src/corecycler/tuner/__init__.py"], tests, package) == [
        "tests/test_b.py",
        "tests/test_d.py",
    ]


def test_every_mutant_is_built_from_the_original_text_even_after_one_was_written(tmp_path):
    path = tmp_path / "sample.py"
    original = "first = 1 < 2\nsecond = 3 < 4\n"
    path.write_text(original)
    total = mutate._count(original, {1, 2})
    path.write_text(mutate._build(path, original, 0, {1, 2}).source)
    built = [mutate._build(path, original, index, {1, 2}) for index in range(total)]
    assert len({mutant.source for mutant in built}) == total


@pytest.mark.req("T26.mutation_hook")
def test_only_a_clean_staged_run_stamps_the_tree_it_checked(monkeypatch, tmp_path):
    diff = "diff --git a/src/x.py b/src/x.py\n+++ b/src/x.py\n@@ -0,0 +1 @@\n+x = 1\n"

    def git(*args):
        if args[0] == "write-tree":
            return "tree-1\n"
        if args[0] == "rev-parse":
            return f"{tmp_path}\n"
        return diff if "src/" in args else ""

    monkeypatch.setattr(mutate, "_git", git)
    monkeypatch.setattr(mutate, "_export", lambda commit, into: None)
    monkeypatch.setattr(mutate, "_baseline", lambda tests, timeout, root: ({}, {}, {}))
    stamp = tmp_path / "mutation-stamp"
    for verdict, commit, stamped in ((1, None, False), (0, "HEAD", False), (0, None, True)):
        monkeypatch.setattr(mutate, "_mutate", lambda *args, verdict=verdict: verdict)
        assert mutate._diff_mode(commit, ["tests/test_x.py"], 10) == verdict
        assert stamp.is_file() is stamped
    assert stamp.read_text() == "tree-1\n"


@pytest.mark.req("T26.mutation_hook")
def test_a_staged_run_judges_what_changed_since_the_last_tree_that_passed_or_else_since_main(monkeypatch, tmp_path):
    asked = []

    def git(*args):
        if args[0] == "diff":
            asked.append(args[args.index("--") - 2 : args.index("--")])
        return {"write-tree": "tree-2\n", "rev-parse": f"{tmp_path}\n"}.get(args[0], "")

    monkeypatch.setattr(mutate, "_git", git)
    stamp = tmp_path / "mutation-stamp"
    assert (mutate._diff_mode(None, None, 10), set(asked)) == (0, {("origin/main", "tree-2")})
    assert stamp.read_text() == "tree-2\n"
    stamp.write_text("tree-1\n")
    asked.clear()
    assert (mutate._diff_mode(None, None, 10), set(asked)) == (0, {("tree-1", "tree-2")})
    assert stamp.read_text() == "tree-2\n"
    stamp.unlink()
    asked.clear()
    assert (mutate._diff_mode("HEAD", None, 10), stamp.exists()) == (0, False)
    assert set(asked) == {("HEAD~1", f"{tmp_path}")}


def _staged_run(monkeypatch, tmp_path, changed, exported=None):
    diffs = {
        name: f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -2 +3,2 @@\n-old\n+new\n+newer\n"
        for name in changed
    }

    def git(*args):
        if args[0] == "write-tree":
            return "tree-1\n"
        if args[0] == "rev-parse":
            return f"{tmp_path}\n"
        under = [name for name in diffs if name.startswith(args[args.index("--") + 1 :])]
        return "\n".join(under) if "--name-only" in args else "".join(diffs[name] for name in under)

    mutated = []

    def clean(targets, tests, timeout, root, cap, baseline, verdicts):
        assert (cap, verdicts.kept) == (0, mutate.REPO / ".devshell" / "mutation-verdicts.jsonl")
        mutated.extend((str(path.relative_to(root)), changes, tests) for path, changes in targets)
        return 0

    def export(commit, into):
        for name, source in (exported or {}).items():
            (into / name).parent.mkdir(parents=True, exist_ok=True)
            (into / name).write_text(source)

    monkeypatch.setattr(mutate, "_git", git)
    monkeypatch.setattr(mutate, "_export", export)
    monkeypatch.setattr(mutate, "_baseline", lambda tests, timeout, root: ({}, {}, {}))
    monkeypatch.setattr(mutate, "_mutate", clean)
    return mutate._diff_mode(None, None, 10), mutated


def test_a_staged_change_mutates_the_lines_it_adds_to_a_script_and_none_of_a_test_or_a_doc(monkeypatch, tmp_path):
    verdict, mutated = _staged_run(monkeypatch, tmp_path, ["docs/x.md", "scripts/tool.py", "tests/test_tool.py"])
    assert (verdict, mutated) == (0, [("scripts/tool.py", [mutate.Hunk(3, 2, ("old",))], ["tests/test_tool.py"])])


def test_a_run_goes_on_only_from_verdicts_of_the_same_content_diff_tests_time_limit_scripts_and_packages(
    monkeypatch, tmp_path
):
    changed, names = ["diff --git a/src/x.py b/src/x.py\n+++ b/src/x.py\n@@ -0,0 +1 @@\n+x = 1\n"], []
    tree = ["tree-1"]

    def git(*args):
        if args[0] == "write-tree":
            return f"{tree[0]}\n"
        if args == ("rev-parse", "HEAD~1^{tree}"):
            return "tree-1\n"
        return f"{tmp_path}\n" if args[0] == "rev-parse" else changed[0] if "src/" in args else ""

    monkeypatch.setattr(mutate, "_git", git)
    monkeypatch.setattr(mutate, "_export", lambda commit, into: None)
    monkeypatch.setattr(mutate, "_baseline", lambda tests, timeout, root: ({}, {}, {}))
    monkeypatch.setattr(mutate, "_mutate", lambda *args: names.append(args[-1].run) or 1)

    def named(commit=None, tests=("tests/test_x.py",), timeout=10):
        mutate._diff_mode(commit, list(tests), timeout)
        return names[-1]

    first = named()
    assert first == named() == named("HEAD~1") != ""
    others = [named(tests=("tests/test_y.py",)), named(timeout=11)]
    with monkeypatch.context() as elsewhere:
        elsewhere.setattr(sys, "path", [*sys.path, "/other/packages"])
        others.append(named())
    with monkeypatch.context() as elsewhere:
        (tmp_path / "mutate.py").write_text("another tool")
        elsewhere.setattr(mutate, "__file__", str(tmp_path / "mutate.py"))
        others.append(named())
    changed[0] = changed[0].replace("x = 1", "x = 2")
    others.append(named())
    changed[0] = changed[0].replace("x = 2", "x = 1")
    tree[0] = "tree-2"
    assert named("HEAD~1") == first
    others.append(named())
    assert len({first, *others}) == 7


def test_a_staged_change_no_test_file_touches_runs_the_test_files_that_reach_it(monkeypatch, tmp_path):
    exported = {
        "src/corecycler/__init__.py": "",
        "src/corecycler/x.py": "",
        "tests/test_y.py": "from corecycler.x import thing\n",
        "tests/_helper.py": "",
    }
    verdict, mutated = _staged_run(monkeypatch, tmp_path, ["src/corecycler/x.py", "tests/_helper.py"], exported)
    assert (verdict, mutated) == (0, [("src/corecycler/x.py", [mutate.Hunk(3, 2, ("old",))], ["tests/test_y.py"])])


def test_a_clean_run_of_a_change_to_scripts_alone_stamps_the_tree_it_checked(monkeypatch, tmp_path):
    assert _staged_run(monkeypatch, tmp_path, ["scripts/tool.py", "tests/test_tool.py"])[0] == 0
    assert (tmp_path / "mutation-stamp").read_text() == "tree-1\n"


def test_a_staged_change_to_src_is_mutated_and_stamped_as_it_always_was(monkeypatch, tmp_path):
    verdict, mutated = _staged_run(monkeypatch, tmp_path, ["docs/x.md", "src/corecycler/x.py", "tests/test_x.py"])
    assert (verdict, mutated) == (0, [("src/corecycler/x.py", [mutate.Hunk(3, 2, ("old",))], ["tests/test_x.py"])])
    assert (tmp_path / "mutation-stamp").read_text() == "tree-1\n"


def test_a_change_with_no_python_line_under_src_or_scripts_mutates_nothing_and_stamps_its_tree(
    monkeypatch, tmp_path, capsys
):
    verdict, mutated = _staged_run(monkeypatch, tmp_path, ["docs/x.md", "scripts/run.sh", "tests/test_x.py"])
    assert (verdict, mutated) == (0, [])
    assert capsys.readouterr().out == "no source lines changed: nothing to mutate\n"
    assert (tmp_path / "mutation-stamp").read_text() == "tree-1\n"


def test_a_change_no_test_touches_imports_or_is_named_for_is_refused_saying_how_to_name_them(
    monkeypatch, tmp_path, capsys
):
    verdict, mutated = _staged_run(monkeypatch, tmp_path, ["scripts/tool.py"])
    assert (verdict, mutated) == (2, [])
    assert "name the tests that prove it with --tests" in capsys.readouterr().out
    assert not (tmp_path / "mutation-stamp").exists()


FAKE_GIT = """import shutil
import sys
import tarfile
from pathlib import Path

command, *rest = sys.argv[1:]
if command == "rev-parse":
    print(Path.cwd())
elif command == "checkout-index" and rest[0] == "--all":
    shutil.copytree("index", rest[1].removeprefix("--prefix="), dirs_exist_ok=True)
elif command == "archive" and Path("commits", rest[0]).is_dir():
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        archive.add(Path("commits", rest[0]), arcname=".")
else:
    sys.exit(f"fatal: {command} {rest}")
"""


def test_git_runs_in_the_repository_the_copy_holds_the_index_or_the_commit_and_a_git_or_tar_failure_stops_it(
    monkeypatch, tmp_path, fake_git
):
    repo = tmp_path / "repo"
    for tree, text in (("index", "staged = 1\n"), ("commits/c0ffee", "committed = 1\n")):
        (repo / tree / "src").mkdir(parents=True)
        (repo / tree / "src" / "a.py").write_text(text)
    fake_git(FAKE_GIT)
    monkeypatch.setattr(mutate, "REPO", repo)
    assert mutate._git("rev-parse", "--show-toplevel") == f"{repo}\n"
    for commit, text in ((None, "staged = 1\n"), ("c0ffee", "committed = 1\n")):
        into = tmp_path / f"copy-{commit}"
        into.mkdir()
        mutate._export(commit, into)
        assert (into / "src" / "a.py").read_text() == text
    with pytest.raises(subprocess.CalledProcessError) as unknown_commit:
        mutate._export("deadbeef", tmp_path / "copy-None")
    with pytest.raises(subprocess.CalledProcessError) as unwritable_copy:
        mutate._export("c0ffee", tmp_path / "missing")
    with pytest.raises(subprocess.CalledProcessError) as failed_git:
        mutate._git("cat-file", "-e", "deadbeef")
    failures = (unknown_commit, unwritable_copy, failed_git)
    assert [failure.value.cmd[:2] for failure in failures] == [["git", "archive"], ["tar", "-x"], ["git", "cat-file"]]


def test_staged_and_commit_run_the_diff_mode_with_the_named_tests_and_timeout(monkeypatch):
    ran = []
    monkeypatch.setattr(mutate, "_diff_mode", lambda *args: ran.append(args) or 7)
    for argv in (
        ["--staged", "--tests", "tests/test_a.py", "--timeout", "45"],
        ["--commit", "HEAD~2", "--timeout", "30"],
    ):
        monkeypatch.setattr(sys, "argv", ["mutate.py", *argv])
        assert mutate.main() == 7
    assert ran == [(None, ["tests/test_a.py"], 45), ("HEAD~2", None, 30)]


def test_src_mutates_each_python_file_under_a_named_directory_and_each_named_file_against_the_named_tests(
    monkeypatch, tmp_path
):
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    for name in ("pkg/b.py", "pkg/a.py", "pkg/sub/c.py", "pkg/notes.txt", "one.py"):
        (tmp_path / name).write_text("x = 1\n")
    ran = []
    baseline = ({}, {}, {})
    monkeypatch.setattr(mutate, "_baseline", lambda *args: ran.append(args) or baseline)
    monkeypatch.setattr(mutate, "_mutate", lambda *args: ran.append(args) or 1)
    argv = ["--src", str(tmp_path / "pkg"), "--src", str(tmp_path / "one.py"), "--tests", "tests/test_a.py"]
    monkeypatch.setattr(sys, "argv", ["mutate.py", *argv, "--max", "4", "--timeout", "45"])
    assert mutate.main() == 1
    targets = [(tmp_path / name, None) for name in ("pkg/a.py", "pkg/b.py", "pkg/sub/c.py", "one.py")]
    tests = ["tests/test_a.py"]
    assert ran == [(tests, 45, mutate.REPO), (targets, tests, 45, mutate.REPO, 4, baseline)]


def test_src_without_max_runs_every_mutant_of_the_named_file_and_restores_it(monkeypatch, tmp_path):
    source = "def f(x):\n    return x < 2\n"
    (tmp_path / "m.py").write_text(source)
    ran = []
    monkeypatch.setattr(mutate, "REPO", tmp_path)
    monkeypatch.setattr(mutate, "_baseline", lambda *args: ({}, {}, {}))
    monkeypatch.setattr(mutate, "_failure", lambda tests, *_step: ran.append(tests) or "killed")
    monkeypatch.setattr(sys, "argv", ["mutate.py", "--src", str(tmp_path / "m.py"), "--tests", "tests/test_m.py"])
    assert mutate.main() == 0
    assert len(ran) == mutate._count(source) > 1
    assert (tmp_path / "m.py").read_text() == source


def test_no_mode_or_src_without_tests_is_a_usage_error_and_a_red_baseline_mutates_nothing(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(mutate, "_diff_mode", lambda *args: pytest.fail("no mode must not run a diff"))
    monkeypatch.setattr(mutate, "_baseline", lambda *args: None)
    monkeypatch.setattr(mutate, "_mutate", lambda *args: pytest.fail("a red baseline must not start the mutants"))
    monkeypatch.setattr(sys, "argv", ["mutate.py", "--src", str(tmp_path), "--tests", "tests/test_a.py"])
    assert mutate.main() == 2
    for argv, reason in (
        (["--tests", "tests/test_a.py"], "one of the arguments --src --staged --commit is required"),
        (["--src", str(tmp_path)], "--src needs --tests"),
    ):
        monkeypatch.setattr(sys, "argv", ["mutate.py", *argv])
        with pytest.raises(SystemExit) as refused:
            mutate.main()
        assert refused.value.code == 2
        assert reason in capsys.readouterr().err


def test_each_and_each_or_and_each_boolean_constant_is_flipped_alone_and_their_operands_are_mutated_too(tmp_path):
    source = "both = a < 1 and b\neither = a or b\nflag = True\n"
    built = [mutate._build(tmp_path / "m.py", source, index) for index in range(mutate._count(source))]
    assert [(mutant.lineno, mutant.description, mutant.source) for mutant in built] == [
        (1, "1 -> 2", "both = a < 2 and b\neither = a or b\nflag = True"),
        (1, "Lt -> LtE", "both = a <= 1 and b\neither = a or b\nflag = True"),
        (1, "And -> Or", "both = a < 1 or b\neither = a or b\nflag = True"),
        (1, "drop And operand 1", "both = b\neither = a or b\nflag = True"),
        (1, "drop And operand 2", "both = a < 1\neither = a or b\nflag = True"),
        (2, "Or -> And", "both = a < 1 and b\neither = a and b\nflag = True"),
        (2, "drop Or operand 1", "both = a < 1 and b\neither = b\nflag = True"),
        (2, "drop Or operand 2", "both = a < 1 and b\neither = a\nflag = True"),
        (3, "True -> False", "both = a < 1 and b\neither = a or b\nflag = False"),
    ]


def test_a_decorator_s_arguments_and_a_dunder_setting_make_no_mutant():
    body = "def f(x):\n    return x < 2\n"
    assert mutate._count("@cache(size=3, typed=True)\n" + body) == mutate._count(body) > 0
    assert mutate._count("__test__ = False\n") == 0 < mutate._count("test = False\n")


def test_a_mutant_knows_the_whole_statement_it_sits_in(tmp_path):
    source = "def f(a, b):\n    return (\n        a\n        < b\n    )\n"
    mutant = mutate._build(tmp_path / "m.py", source, 0)
    assert (mutant.description, mutant.lineno, mutant.span) == ("Lt -> LtE", 3, (2, 5))


DELETIONS = (
    '"""Module docstring."""\n'
    "import os\n"
    "LIMIT = 5\n"
    "print(LIMIT)\n"
    "\n"
    "\n"
    "class C:\n"
    "    STEP = 2\n"
    "\n"
    "    def f(self, beat, items):\n"
    '        """Docstring."""\n'
    "        import json\n"
    "        global LIMIT\n"
    "        seen: int\n"
    "        beat.between(\n"
    "            items,\n"
    "        )\n"
    "        total = 0\n"
    "        total += len(items)\n"
    "        self.seen: int = total\n"
    "        if not items:\n"
    "            raise ValueError(total)\n"
    "        del items[0]\n"
    "        for item in items:\n"
    "            if item:\n"
    "                continue\n"
    "            break\n"
    "        ...\n"
    "        pass\n"
    "        return json.dumps(total)\n"
    "\n"
    "\n"
    "async def g(lock):\n"
    "    await lock.acquire()\n"
)


def test_each_simple_statement_inside_a_function_is_deleted_alone_as_pass_and_nothing_else_is(tmp_path):
    built = [mutate._build(tmp_path / "src" / "m.py", DELETIONS, index) for index in range(mutate._count(DELETIONS))]
    deleted = [mutant for mutant in built if mutant.description == "delete statement"]
    spans = [(15, 17), (18, 18), (19, 19), (20, 20), (22, 22), (23, 23), (26, 26), (27, 27), (30, 30), (34, 34)]
    assert [mutant.span for mutant in deleted] == spans
    assert {(mutant.lineno, mutant.at_import) for mutant in deleted} == {(first, False) for first, _ in spans}
    lines = DELETIONS.splitlines()
    for mutant, (first, last) in zip(deleted, spans, strict=True):
        indent = lines[first - 1][: len(lines[first - 1]) - len(lines[first - 1].lstrip())]
        expected = "\n".join([*lines[: first - 1], f"{indent}pass", *lines[last:]])
        assert mutant.source == ast.unparse(ast.parse(expected))


def test_a_deletion_obeys_the_changed_lines_and_a_reviewed_equivalent_mutant():
    source = "def f(beat):\n    beat.between()\n    beat.idle()\n"
    assert mutate._count(source) == 2
    assert mutate._count(source, {3}) == 1
    reviewed = source.replace("idle()", "idle()  # equivalent-mutant: nothing reads the idle beat here")
    assert mutate._count(reviewed) == 1


def test_a_return_of_none_that_ends_a_function_is_never_deleted_but_an_early_one_is(tmp_path):
    source = (
        "def f(x):\n    if x:\n        return None\n    x.go()\n    return None\n\n\n"
        "def g(x):\n    x.stop()\n    return\n\n\ndef h(x):\n    return x\n"
    )
    built = [mutate._build(tmp_path / "m.py", source, index) for index in range(mutate._count(source))]
    assert [mutant.lineno for mutant in built if mutant.description == "delete statement"] == [3, 4, 9, 14]


def test_a_mutant_runs_only_the_tests_that_executed_its_statement_short_ones_first_else_the_whole_selection(
    tmp_path,
):
    mutant = mutate.Mutant(tmp_path / "src" / "m.py", 3, "swap comparison", "Lt -> LtE", "", (2, 5))
    one, two, slow = "tests/test_a.py::test_one", "tests/test_b.py::test_two", "tests/test_b.py::test_slow"
    covered = {"src/m.py": {2: frozenset({one, slow}), 4: frozenset({two}), 9: frozenset({"tests/test_c.py::x"})}}
    durations = {one: 0.1, two: mutate.SHORT_S, slow: mutate.SHORT_S + 0.1}
    everything = ["tests/test_a.py", "tests/test_b.py"]
    assert mutate._tiers(mutant, covered, durations, everything, tmp_path, {}) == [[one, two], [slow]]
    assert mutate._tiers(mutant, covered, {}, everything, tmp_path, {}) == [[one, slow, two]]
    assert mutate._tiers(mutant, {}, durations, everything, tmp_path, {}) == [everything]


def test_a_mutant_also_run_outside_any_test_runs_the_tests_that_name_it_first_and_the_whole_selection_last(
    tmp_path,
):
    mutant = mutate.Mutant(tmp_path / "src" / "m.py", 3, "swap comparison", "Lt -> LtE", "", (2, 5))
    one, slow = "tests/test_a.py::test_one", "tests/test_b.py::test_slow"
    durations = {one: 0.1, slow: mutate.SHORT_S + 0.1}
    everything = ["tests/test_a.py", "tests/test_b.py"]
    unnamed = {"src/m.py": {1: frozenset({""}), 3: frozenset({"", one, slow})}}
    assert mutate._tiers(mutant, unnamed, durations, everything, tmp_path, {}) == [[one], [slow], everything]
    only_unnamed = {"src/m.py": {1: frozenset({one}), 3: frozenset({""})}}
    assert mutate._tiers(mutant, only_unnamed, durations, everything, tmp_path, {}) == [everything]
    at_import = {"src/m.py": {3: frozenset({"", one})}}
    assert mutate._tiers(mutant, at_import, durations, everything, tmp_path, {}) == [[one], everything]


def test_a_mutant_in_code_that_runs_at_import_runs_the_tests_that_ran_its_file_then_the_whole_selection(tmp_path):
    source = (
        "LIMIT = 5\n\n\nclass C:\n    STEP = 2\n\n    def f(self, x=3):\n        return x > LIMIT\n\n\n"
        "next_one = lambda y: y + 7\n\n\ndef g(z=11): return z\n"
    )
    built = [mutate._build(tmp_path / "src" / "m.py", source, index) for index in range(mutate._count(source))]
    assert {(mutant.description, mutant.at_import) for mutant in built} == {
        ("5 -> 6", True),
        ("2 -> 3", True),
        ("3 -> 4", True),
        ("Gt -> GtE", False),
        ("7 -> 8", False),
        ("Add -> Sub", False),
        ("11 -> 12", True),
        ("delete statement", False),
    }
    limit = next(mutant for mutant in built if mutant.description == "5 -> 6")
    first_importer = {"src/m.py": {1: frozenset({"tests/test_a.py::test_one"})}}
    everything = ["tests/test_a.py", "tests/test_b.py"]
    one, two, slow = "tests/test_a.py::test_one", "tests/test_b.py::test_two", "tests/test_b.py::test_slow"
    assert mutate._tiers(limit, first_importer, {}, everything, tmp_path, {}) == [[one], everything]
    users = {"src/m.py": {1: frozenset({"", one}), 8: frozenset({two, slow}), 14: frozenset({one})}}
    durations = {one: 0.1, two: mutate.SHORT_S, slow: mutate.SHORT_S + 0.1}
    assert mutate._tiers(limit, users, durations, everything, tmp_path, {}) == [[one, two], [slow], everything]
    assert mutate._tiers(limit, {"src/m.py": {1: frozenset({""})}}, {}, everything, tmp_path, {}) == [everything]
    assert mutate._tiers(limit, {"src/other.py": {1: frozenset({one})}}, {}, everything, tmp_path, {}) == [everything]
    compare = next(mutant for mutant in built if mutant.description == "Gt -> GtE")
    called_at_import = {"src/m.py": {1: frozenset({one}), compare.lineno: frozenset({one}), 14: frozenset({two})}}
    assert mutate._tiers(compare, called_at_import, {}, everything, tmp_path, {}) == [[one, two], everything]
    called_by_two = {"src/m.py": {1: frozenset({one}), compare.lineno: frozenset({one, two})}}
    assert mutate._tiers(compare, called_by_two, {}, everything, tmp_path, {}) == [[one, two]]
    default = next(mutant for mutant in built if mutant.description == "11 -> 12")
    default_called_by_two = {"src/m.py": {1: frozenset({one}), default.lineno: frozenset({one, two})}}
    assert mutate._tiers(default, default_called_by_two, {}, everything, tmp_path, {}) == [[one, two], everything]


def test_a_mutant_killed_by_a_short_test_never_starts_the_long_ones_and_a_survivor_runs_both(monkeypatch, tmp_path):
    source = tmp_path / "src" / "m.py"
    source.parent.mkdir()
    source.write_text("def flag():\n    return 1 < 2\n")
    short, long = "tests/test_m.py::test_short", "tests/test_m.py::test_long"
    baseline = ({"src/m.py": {1: frozenset({short}), 2: frozenset({short, long})}}, {long: mutate.SHORT_S * 10}, {})
    for killing, verdict, runs in ((short, 0, [[short]]), (None, 1, [[short], [long]])):
        ran = []

        def failure(tests, timeout, root, env, writable, need_mb, most, killing=killing, ran=ran):
            ran.append(tests)
            return "killed" if killing in tests else None

        monkeypatch.setattr(mutate, "_failure", failure)
        assert mutate._mutate([(source, None)], [], 10, tmp_path, 0, baseline) == verdict
        assert ran == runs * mutate._count("def flag():\n    return 1 < 2\n")
    assert source.read_text() == "def flag():\n    return 1 < 2\n"


def test_a_mutant_first_runs_the_likely_tests_that_ran_its_line_then_all_others_the_ones_that_hold_most_last(tmp_path):
    mutant = mutate.Mutant(tmp_path / "src" / "m.py", 2, "swap comparison", "Lt -> LtE", "", (2, 2))
    quick = [f"tests/test_a.py::test_{n:02d}" for n in range(12)]
    slow, large = "tests/test_b.py::test_slow", "tests/test_b.py::test_large"
    elsewhere = "tests/test_c.py::test_elsewhere"
    durations = {slow: mutate.SHORT_S + 1}
    held = {slow: mutate.fit.FIRST_PEAK_MB, large: mutate.fit.FIRST_PEAK_MB + 1}

    def tiers(tests, likely):
        covered = {"src/m.py": {1: frozenset({elsewhere}), 2: frozenset(tests)}}
        return mutate._tiers(mutant, covered, durations, [], tmp_path, held, likely)

    everything = [*quick, slow, large]
    others = [test for test in quick if test not in (quick[5], quick[3])]
    assert tiers(everything, [large, quick[5], elsewhere, quick[3]]) == [[large, quick[5], quick[3]], others, [slow]]
    assert tiers(everything, []) == [quick, [slow], [large]]
    assert tiers(everything, quick[::-1]) == [quick[: -mutate.SERIAL_UP_TO - 1 : -1], quick[:4], [slow], [large]]
    assert tiers(quick[: mutate.SERIAL_UP_TO], [quick[2]]) == [
        [quick[2], *(test for test in quick[: mutate.SERIAL_UP_TO] if test != quick[2])]
    ]
    assert tiers(quick[: mutate.SERIAL_UP_TO + 1], [quick[2]])[0] == [quick[2]]


def test_a_step_is_sized_by_what_its_own_tests_held_and_one_with_an_unmeasured_test_by_the_most_any_held():
    held = {"t.py::a": 300, "t.py::b": 900, "t.py::c": 5200}
    tiers = (["t.py::a", "t.py::b"], ["t.py::a"], ["t.py::a", "t.py::new"], ["t.py"])
    assert [mutate._need(tier, held) for tier in tiers] == [900, 300, 5200, 5200]
    assert mutate._need(["t.py::a"], {}) is None


@pytest.mark.parametrize(
    ("output", "test"),
    [
        ("x\nFAILED t.py::a - assert 1 == 2\n1 failed", "t.py::a"),
        ("FAILED t.py::a", "t.py::a"),
        ("ERROR t.py::a[x - y] - OSError: gone", "t.py::a[x - y]"),
        ("E   FAILED t.py::a - quoted", None),
        ("'FAILED t.py::a - quoted'", None),
        ("FAILED t.py::ab - assert 1 == 2", None),
        ("the test selection was stuck", None),
    ],
)
def test_the_test_that_caught_a_mutant_is_the_one_pytest_names_failed(output, test):
    assert mutate._caught_by(output, ["t.py::a", "t.py::a[x - y]"]) == test


QUICK = [f"tests/test_m.py::test_{n:02d}" for n in range(12)]
SLOW = "tests/test_m.py::test_slow"
OTHERS = [test for test in QUICK if test != QUICK[7]]


@pytest.fixture
def six_mutants(monkeypatch, tmp_path):
    """Two functions of three mutants each, the second of each caught by a quick test and the others by a slow one."""
    source = tmp_path / "src" / "m.py"
    source.parent.mkdir()
    source.write_text("def one(x):\n    return x < 1\n\n\ndef two(x):\n    return x < 2\n")
    lines = frozenset({*QUICK, SLOW})
    cpu = {SLOW: mutate.SHORT_S + 1}
    baseline = ({"src/m.py": {1: frozenset(), 2: lines, 6: lines}}, cpu, dict.fromkeys(lines, 300))
    run = SimpleNamespace(steps=[], needs=set(), stop_after=None, missed="", source=source, cpu=cpu)

    def failure(tests, timeout, root, env, writable, need_mb, most):
        if len(run.steps) == run.stop_after:
            raise mutate.fit.Starved("free memory stays under the floor")
        run.steps.append(tests)
        run.needs.add(need_mb)
        catches = QUICK[7] if "x <= " in source.read_text() else SLOW
        if catches not in tests or (run.missed and run.missed in source.read_text()):
            return None
        return f"FAILED {catches} - assert 1 == 2"

    def go(name):
        run.steps.clear()
        verdicts = mutate.Verdicts(tmp_path / "verdicts.jsonl", name)
        changes = [mutate.Hunk(2, 1, ()), mutate.Hunk(6, 1, ())]
        ended = mutate._mutate([(source, changes)], [], 10, tmp_path, 0, baseline, verdicts)
        return ended, list(run.steps)

    monkeypatch.setattr(mutate, "_failure", failure)
    run.go, run.kept = go, tmp_path / "verdicts.jsonl"
    return run


def test_the_test_that_caught_a_mutant_runs_first_for_the_next_one_and_for_the_same_one_in_a_later_run(six_mutants):
    assert [(made.lineno, made.description) for made in _built(six_mutants.source.read_text())] == [
        (2, "1 -> 2"),
        (2, "Lt -> LtE"),
        (2, "delete statement"),
        (6, "2 -> 3"),
        (6, "Lt -> LtE"),
        (6, "delete statement"),
    ]
    all_three = [[QUICK[7]], OTHERS, [SLOW]]
    assert six_mutants.go("one") == (0, [QUICK, [SLOW], QUICK, *all_three, *all_three, [QUICK[7]], *all_three])
    assert six_mutants.needs == {300}
    again = [[SLOW], [QUICK[7]], [SLOW, QUICK[7]], [SLOW, QUICK[7]], [QUICK[7]], [SLOW, QUICK[7]]]
    assert six_mutants.go("two") == (0, again)
    six_mutants.kept.write_text(six_mutants.kept.read_text() + '["two", "cut sho')
    assert six_mutants.go("three") == (0, again)
    assert len(six_mutants.kept.read_text().splitlines()) == 12


def test_a_test_at_the_limit_of_a_short_one_is_tried_first_for_the_next_mutant(six_mutants):
    six_mutants.cpu[SLOW] = mutate.SHORT_S
    assert six_mutants.go("one")[1][1] == [SLOW]


def test_a_run_that_was_cut_short_goes_on_from_its_verdicts_and_a_run_of_another_input_starts_over(six_mutants, capsys):
    six_mutants.go("one")
    six_mutants.stop_after, six_mutants.missed = 4, "x < 3"
    with pytest.raises(mutate.fit.Starved):
        six_mutants.go("two")
    assert six_mutants.steps == [[SLOW], [QUICK[7]], [SLOW, QUICK[7]], [SLOW, QUICK[7]]]
    six_mutants.stop_after = None
    capsys.readouterr()
    ended, steps = six_mutants.go("two")
    assert (ended, steps) == (1, [[SLOW], QUICK, [QUICK[7]], [SLOW, QUICK[7]]])
    out = capsys.readouterr().out
    assert "3 verdicts kept from a run of this same input that was cut short" in out
    assert "mutants 6  killed 5  survived 1" in out
    assert "  SURVIVED src/m.py:6  2 -> 3" in out
    ended, steps = six_mutants.go("two")
    assert (ended, steps) == (1, [])
    assert "6 verdicts kept" in capsys.readouterr().out
    six_mutants.missed = ""
    survived_before = [[QUICK[7]], OTHERS, [SLOW]]
    assert six_mutants.go("three") == (
        0,
        [[SLOW], [QUICK[7]], [SLOW, QUICK[7]], *survived_before, [QUICK[7]], [SLOW, QUICK[7]]],
    )
    assert "verdicts kept" not in capsys.readouterr().out


def test_two_mutants_that_read_the_same_keep_a_verdict_each(monkeypatch, tmp_path):
    source = tmp_path / "src" / "m.py"
    source.parent.mkdir()
    source.write_text("def one(x):\n    return x + 1\n\n\ndef two(x):\n    return x + 1\n")
    second = "def two(x):\n    return x - 1"
    monkeypatch.setattr(mutate, "_failure", lambda *_step: None if second in source.read_text() else "killed")
    for _ in range(2):
        verdicts = mutate.Verdicts(tmp_path / "verdicts.jsonl", "one")
        assert mutate._mutate([(source, None)], ["t.py"], 10, tmp_path, 0, ({}, {}, {}), verdicts) == 1
    kept = [json.loads(line) for line in (tmp_path / "verdicts.jsonl").read_text().splitlines()]
    assert len(kept) == 6
    assert [mutant for _, mutant, mark, *_ in kept if mark == "S"] == [
        "src/m.py: swap arithmetic, Add -> Sub: return x + 1 (2)"
    ]


def test_a_kept_hang_is_told_with_its_reason_by_the_run_that_goes_on(monkeypatch, tmp_path, capsys):
    source = tmp_path / "src" / "m.py"
    source.parent.mkdir()
    source.write_text("def f():\n    pass\n    return 1\n")
    hung = f"t.py::a {mutate.fit.OVER}: 9.0 s of CPU, 1.0 s allowed"
    monkeypatch.setattr(mutate, "_failure", lambda *_step: hung)
    for _ in range(2):
        verdicts = mutate.Verdicts(tmp_path / "verdicts.jsonl", "one")
        assert mutate._mutate([(source, None)], ["t.py"], 10, tmp_path, 0, ({}, {}, {}), verdicts) == 0
        assert f"  HUNG src/m.py:3  1 -> 2: {hung}" in capsys.readouterr().out


def test_each_test_may_use_five_times_its_baseline_cpu_time_and_ten_seconds_more(monkeypatch, tmp_path):
    seen = {}

    def run(targets, tests, timeout, root, cap, baseline, env, writable, verdicts):
        seen.update(json.loads(Path(env[mutate.fit.BUDGET]).read_text()))
        return 7

    monkeypatch.setattr(mutate, "_run", run)
    assert mutate._mutate([], [], 10, tmp_path, 0, ({}, {"t.py::a": 2.0, "t.py::b": 0.0}, {})) == 7
    assert seen == {"t.py::a": 20.0, "t.py::b": 10.0}


def test_a_mutant_that_spins_its_test_is_killed_at_its_cpu_budget_not_at_the_whole_timeout(
    monkeypatch, tmp_path, capsys
):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    source = tmp_path / "src" / "m.py"
    source.write_text("def wait(ready):\n    while not ready():\n        pass\n    return True\n")
    (tmp_path / "tests" / "test_m.py").write_text(
        'import sys\nfrom pathlib import Path\n\nsys.path.insert(0, str(Path(__file__).parent.parent / "src"))\n'
        "from m import wait\n\n\ndef test_wait():\n    asked = [False]\n"
        "    assert wait(lambda: asked.__setitem__(0, True) is None)\n    assert asked[0]\n"
    )
    test = "tests/test_m.py::test_wait"
    baseline = ({"src/m.py": {1: frozenset({""}), 2: frozenset({test})}}, {test: 0.01}, {})
    monkeypatch.setattr(mutate, "CPU_FLOOR_S", 1.0)
    assert mutate._mutate([(source, [mutate.Hunk(2, 1, ())])], [test], 300, tmp_path, 0, baseline) == 0
    out = capsys.readouterr().out
    assert "mutants 2  killed 2  survived 0" in out
    assert sorted(out.splitlines()[1]) == [".", "T"]
    assert f"  HUNG src/m.py:2  drop not: {test} {mutate.fit.OVER}: " in out and out.count("  HUNG ") == 1


def test_a_step_gets_a_worker_more_for_each_share_of_test_time_a_start_costs_and_all_when_that_is_unknown():
    cpu = {"t.py::a": 0.1, "t.py::b": mutate.START_S - 0.1, "t.py::c": 2 * mutate.START_S}
    tiers = (["t.py::a"], ["t.py::a", "t.py::b"], ["t.py::c", "t.py::a"], ["t.py::a", "t.py::new"], ["t.py"])
    assert [mutate._workers(tier, cpu) for tier in tiers] == [1, 2, 3, None, None]


def test_a_mutant_s_step_is_given_the_workers_and_the_memory_its_tests_need(monkeypatch, tmp_path):
    source = tmp_path / "src" / "m.py"
    source.parent.mkdir()
    source.write_text("def f(x):\n    return x < 1\n")
    asked = []
    monkeypatch.setattr(
        mutate.fit, "run", lambda *_args, most, need_mb, **_rest: asked.append((most, need_mb)) or (True, "")
    )
    tests = [f"t.py::test_{n}" for n in range(4)]
    baseline = (
        {"src/m.py": {1: frozenset(), 2: frozenset(tests)}},
        dict.fromkeys(tests, 1.5),
        dict.fromkeys(tests, 300),
    )
    assert mutate._mutate([(source, None)], [], 10, tmp_path, 1, baseline) == 1
    assert asked == [(2, 300)]


def test_the_newest_killers_are_tried_first_and_the_oldest_drop_out():
    verdicts = mutate.Verdicts()
    for n in range(mutate.SERIAL_UP_TO + 1):
        verdicts.add(f"mutant {n}", ".", "", f"t.py::test_{n}", True)
    verdicts.add("another", ".", "", "t.py::test_3", True)
    verdicts.add("survivor", "S", "", None, True)
    newest = [3, *(n for n in range(mutate.SERIAL_UP_TO, 0, -1) if n != 3)]
    assert verdicts.likely("unknown") == [f"t.py::test_{n}" for n in newest]
    assert verdicts.likely("mutant 0") == ["t.py::test_0", *(f"t.py::test_{n}" for n in newest)]


def test_the_baseline_maps_each_line_to_the_tests_that_executed_it(tmp_path):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
    (tmp_path / "src" / "pkg" / "mod.py").write_text("def one():\n    return 1\n\n\ndef two():\n    return 2\n")
    (tmp_path / "tests").mkdir()
    head = 'import sys\nfrom pathlib import Path\n\nsys.path.insert(0, str(Path(__file__).parent.parent / "src"))\n'
    (tmp_path / "tests" / "test_one.py").write_text(
        head + "from pkg.mod import one\n\n\ndef test_one():\n    assert one() == 1\n"
    )
    (tmp_path / "tests" / "test_two.py").write_text(
        head + "from pkg.mod import two\n\n\ndef test_two():\n    assert two() == 2\n"
    )
    (tmp_path / "tests" / "test_three.py").write_text(
        head
        + "import time\n\nfrom pkg.mod import one\n\n\ndef test_three():\n    end = time.process_time() + 0.3\n"
        + "    while time.process_time() < end:\n        pass\n    assert one() == 1\n"
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "tool.py").write_text("def four():\n    return 4\n")
    (tmp_path / "tests" / "test_tool.py").write_text(
        head.replace('"src"', '"scripts"') + "from tool import four\n\n\ndef test_tool():\n    assert four() == 4\n"
    )
    named = [
        "tests/test_one.py::test_one",
        "tests/test_three.py::test_three",
        "tests/test_tool.py::test_tool",
        "tests/test_two.py::test_two",
    ]
    cover, cpu, held = mutate._baseline(named, 120, tmp_path)
    assert set(cpu) == set(held) == set(named)
    assert min(held.values()) > 10
    assert cpu["tests/test_three.py::test_three"] > 0.2 > cpu["tests/test_one.py::test_one"]
    lines = cover["src/pkg/mod.py"]
    assert lines[2] == frozenset({"tests/test_one.py::test_one", "tests/test_three.py::test_three"})
    assert lines[6] == frozenset({"tests/test_two.py::test_two"})
    assert "" in lines[1]
    assert cover["scripts/tool.py"][2] == frozenset({"tests/test_tool.py::test_tool"})


def _built(source, lines=None, path=Path("m.py")):
    return [mutate._build(path, source, index, lines) for index in range(mutate._count(source, lines, path))]


def _made(source, operator, lines=None, path=Path("m.py")):
    made = [mutant for mutant in _built(source, lines, path) if mutant.operator == operator]
    return sorted((mutant.lineno, mutant.description, mutant.source) for mutant in made)


def _edited(source, old, new):
    assert source.count(old) == 1
    return ast.unparse(ast.parse(source.replace(old, new)))


def test_each_operand_of_an_and_or_an_or_is_dropped_alone_once_at_the_line_it_sits_on():
    source = "ready = a and b and c\nquiet = not (a or b)\nwhole = (\n    a\n    and b\n)\n"
    split = "(\n    a\n    and b\n)"
    assert _made(source, "drop operand") == sorted(
        [
            (1, "drop And operand 1", _edited(source, "a and b and c", "b and c")),
            (1, "drop And operand 2", _edited(source, "a and b and c", "a and c")),
            (1, "drop And operand 3", _edited(source, "a and b and c", "a and b")),
            (2, "drop Or operand 1", _edited(source, "not (a or b)", "not b")),
            (2, "drop Or operand 2", _edited(source, "not (a or b)", "not a")),
            (4, "drop And operand 1", _edited(source, split, "b")),
            (5, "drop And operand 2", _edited(source, split, "a")),
        ]
    )
    assert _made(source, "drop operand", {5}) == [(5, "drop And operand 2", _edited(source, split, "a"))]


def test_a_long_and_or_or_in_a_chain_or_an_exiting_sibling_test_leaves_every_mutant_buildable_on_added_lines():
    chain = "def f(a, b, c, d):\n    if d:\n        return 1\n    elif a and b and c:\n        return 2\n"
    siblings = "def f(a, b, c, d):\n    if a or b or c:\n        return 1\n    if d:\n        return 2\n"
    assert _made(chain, "drop operand", {2, 4}) == [
        (4, "drop And operand 1", _edited(chain, "a and b and c", "b and c")),
        (4, "drop And operand 2", _edited(chain, "a and b and c", "a and c")),
        (4, "drop And operand 3", _edited(chain, "a and b and c", "a and b")),
    ]
    assert _made(siblings, "drop operand", {2, 4}) == [
        (2, "drop Or operand 1", _edited(siblings, "a or b or c", "b or c")),
        (2, "drop Or operand 2", _edited(siblings, "a or b or c", "a or c")),
        (2, "drop Or operand 3", _edited(siblings, "a or b or c", "a or b")),
    ]


FORCED = (
    "def g(a, b, items):\n"
    "    if a:\n"
    "        return [x for x in items if x > 0]\n"
    "    elif b:\n"
    "        return 1 if a else 2\n"
    "    while a:\n"
    "        a = a.next\n"
)


def test_an_if_an_elif_a_conditional_and_a_filter_are_forced_true_and_false_and_a_while_false_only():
    edits = (
        (2, "    if a:", "    if {}:"),
        (3, "if x > 0]", "if {}]"),
        (4, "elif b:", "elif {}:"),
        (5, "1 if a", "1 if {}"),
    )
    forced = [
        (line, f"condition -> {value}", _edited(FORCED, old, new.format(value)))
        for line, old, new in edits
        for value in (True, False)
    ]
    stopped = (6, "condition -> False", _edited(FORCED, "while a:", "while False:"))
    assert _made(FORCED, "force condition") == sorted([*forced, stopped])
    inside = {(mutant.lineno, mutant.description) for mutant in _built(FORCED)}
    assert {(3, "Gt -> GtE"), (5, "1 -> 2")} <= inside


def test_drop_not_takes_away_a_not_and_leaves_any_other_unary_operator():
    assert _made("y = -x\nz = not x\n", "drop not") == [(2, "drop not", "y = -x\nz = x")]


def test_a_constant_test_if_type_checking_and_a_test_inside_an_f_string_are_never_forced():
    for kept, forced in (
        ("if True:\n    x = 1\n", "if ready:\n    x = 1\n"),
        ("while True:\n    x = 1\n", "while ready:\n    x = 1\n"),
        ("if TYPE_CHECKING:\n    import os\n", "if CHECKING:\n    import os\n"),
        ('x = f"{1 if a else 2}"\n', "x = 1 if a else 2\n"),
        ('x = f"{[i for i in a if i]}"\n', "x = [i for i in a if i]\n"),
    ):
        assert _made(kept, "force condition") == []
        assert _made(forced, "force condition") != []
    after = 'x = f"{1 if a else 2}"\ny = 1 if a else 2\n'
    made = [(line, description) for line, description, _ in _made(after, "force condition")]
    assert made == [(2, "condition -> False"), (2, "condition -> True")]
    inside = [(mutant.lineno, mutant.description) for mutant in _built('x = f"{n + 1 if a else 2}"\n')]
    assert sorted(inside) == [(1, "1 -> 2"), (1, "2 -> 3"), (1, "Add -> Sub")]


def test_a_membership_drops_each_element_of_a_literal_and_each_operand_of_a_union_but_none_inside_it():
    source = (
        "hit = x in {A, B}\nmiss = x not in (A,)\nlisted = x in [A]\n"
        "known = x in KNOWN | {C} | LATER\nsole = x in {A}\nequal = x == (A, B)\nsummed = x in A + B\n"
    )
    union = "KNOWN | {C} | LATER"
    assert _made(source, "narrow membership") == sorted(
        [
            (1, "drop A", _edited(source, "{A, B}", "{B}")),
            (1, "drop B", _edited(source, "{A, B}", "{A}")),
            (2, "drop A", _edited(source, "(A,)", "()")),
            (3, "drop A", _edited(source, "[A]", "[]")),
            (4, "drop KNOWN", _edited(source, union, "{C} | LATER")),
            (4, "drop {C}", _edited(source, union, "KNOWN | LATER")),
            (4, "drop LATER", _edited(source, union, "KNOWN | {C}")),
            (5, "drop A", _edited(source, "x in {A}\n", "x in {*()}\n")),
        ]
    )


TYPES = (
    "from enum import Enum\n"
    "\n"
    'Stage = Enum("Stage", "STEADY SOAK MEMORY")\n'
    'Mode = Enum("Mode", "A B")\n'
    "ALLCORE = frozenset({Stage.STEADY, Stage.SOAK})\n"
    "SIZES: tuple[int, ...] = (1, 2)\n"
    "MODES = {Mode.A, Stage.MEMORY}\n"
    "DERIVED = ALLCORE | {Stage.MEMORY}\n"
    'NAMES = ["a", "b"]\n'
)
SESSION = (
    "from corecycler.absent import gone\n"
    "from corecycler.types import ALLCORE, DERIVED, MODES, NAMES, Stage\n"
    "from corecycler.types import SIZES as KINDS\n"
    "from other.types import ALLCORE as ELSEWHERE\n"
    "\n"
    'LOCAL = set(("x", "y"))\n'
    'SPREAD = (*LOCAL, "z")\n'
    'ORDERED = sorted({"p", "q"})\n'
    "def judge(entry, size, mode, name, word):\n"
    "    steady = entry in ALLCORE\n"
    "    small = size not in KINDS\n"
    "    moded = mode in MODES\n"
    "    derived = entry in DERIVED\n"
    "    named = name in NAMES\n"
    "    local = word in LOCAL\n"
    "    other = entry in ELSEWHERE\n"
    "    spread = word in SPREAD\n"
    "    ordered = word in ORDERED\n"
    "    return steady, small, moded, derived, named, local, other, spread, ordered, gone, Stage\n"
)


def _without(line, use, name, member):
    narrowed = use.replace(name, f"{{m for m in {name} if m != {member}}}")
    return (line, f"drop {member} from {name}", _edited(SESSION, use, narrowed))


def test_a_name_bound_to_a_literal_set_here_or_through_one_corecycler_import_is_narrowed_member_by_member(tmp_path):
    for package in ("corecycler", "other"):
        (tmp_path / "src" / package).mkdir(parents=True)
        (tmp_path / "src" / package / "types.py").write_text(TYPES)
    local = [
        _without(15, "word in LOCAL\n", "LOCAL", "'x'"),
        _without(15, "word in LOCAL\n", "LOCAL", "'y'"),
        _without(17, "word in SPREAD\n", "SPREAD", "'z'"),
    ]
    imported = [
        _without(10, "entry in ALLCORE\n", "ALLCORE", "Stage.STEADY"),
        _without(10, "entry in ALLCORE\n", "ALLCORE", "Stage.SOAK"),
        _without(11, "size not in KINDS\n", "KINDS", "1"),
        _without(11, "size not in KINDS\n", "KINDS", "2"),
        _without(12, "mode in MODES\n", "MODES", "Stage.MEMORY"),
    ]
    in_package = tmp_path / "src" / "corecycler" / "session.py"
    assert _made(SESSION, "narrow membership", path=in_package) == sorted([*imported, *local])
    assert _made(SESSION, "narrow membership", path=tmp_path / "session.py") == sorted(local)
    assert mutate._count(SESSION) == mutate._count(SESSION, path=tmp_path / "session.py")


ARMS = (
    "def f(x):\n"
    "    if x > 1:\n"
    "        y = 1\n"
    "    elif x < 0:\n"
    "        y = 2\n"
    "    elif x == 0:\n"
    "        y = 3\n"
    "    else:\n"
    "        y = 4\n"
    "    if y > 2:\n"
    "        return y\n"
    "    if y < 0:\n"
    "        raise ValueError(y)\n"
)


def test_two_adjacent_arms_of_a_chain_or_two_exiting_sibling_ifs_swap_once_where_either_test_is_mutated():
    one, two, three = (
        "    if x > 1:\n        y = 1\n",
        "    elif x < 0:\n        y = 2\n",
        "    elif x == 0:\n        y = 3\n",
    )
    first = _edited(ARMS, one + two, "    if x < 0:\n        y = 2\n    elif x > 1:\n        y = 1\n")
    second = _edited(ARMS, two + three, three + two)
    exits = "    if y > 2:\n        return y\n", "    if y < 0:\n        raise ValueError(y)\n"
    siblings = _edited(ARMS, exits[0] + exits[1], exits[1] + exits[0])
    everywhere = [(2, "swap arms", first), (4, "swap arms", second), (10, "swap arms", siblings)]
    assert _made(ARMS, "swap arms") == everywhere
    assert _made(ARMS, "swap arms", {12}) == [(12, "swap arms", siblings)]
    assert _made(ARMS, "swap arms", {11, 12}) == [(12, "swap arms", siblings)]
    assert _made(ARMS, "swap arms", {6, 7}) == [(6, "swap arms", second)]
    assert _made(ARMS, "swap arms", {3, 5, 11, 13}) == []
    spans = {mutant.lineno: mutant.span for mutant in _built(ARMS) if mutant.operator == "swap arms"}
    assert spans == {2: (2, 9), 4: (4, 9), 10: (10, 11)}
    second_added = {mutant.lineno: mutant.span for mutant in _built(ARMS, {6, 7, 12}) if mutant.operator == "swap arms"}
    assert second_added == {6: (4, 9), 12: (10, 11)}


def _arms(first, second, body="y = 1", other="y = 2"):
    return f"def f(n, m, mode):\n    if {first}:\n        {body}\n    elif {second}:\n        {other}\n"


def test_arms_with_identical_bodies_or_tests_on_two_values_of_one_expression_never_swap_and_any_others_do():
    for kept in (
        _arms("n > 1", "m < 0", other="y = 1"),
        _arms("mode is Mode.A", "mode is Mode.B"),
        _arms("n == 1", "n == 2"),
        _arms("n is None", "n == 3"),
        "def f(n):\n    if n > 1:\n        return 1\n    else:\n        n = 0\n    if n < 0:\n        return 2\n",
        "def f(n):\n    if n > 1:\n        n = 1\n    if n < 0:\n        return 2\n",
        "def f(n):\n    if n > 1:\n        return 1\n    if n < 0:\n        n = 2\n",
        "def f(n):\n    if n > 1:\n        return 1\n    return 2\n",
        "def f(n):\n    n += 1\n    if n > 1:\n        return 1\n",
    ):
        assert _made(kept, "swap arms") == []
    for swapped in (
        _arms("n == 1", "n == 1"),
        _arms("n == 1", "m == 2"),
        _arms("n == 1", "n > 2"),
        _arms("n > 2", "n == 1"),
        _arms("n > 2", "m < 0"),
        _arms("n != 1", "n != 2"),
    ):
        assert [line for line, _, _ in _made(swapped, "swap arms")] == [2]


REVERTED = (
    "LIMIT = 2\n"
    "\n"
    "\n"
    "def f(run, ready):\n"
    "    finished = run.backend.finished(run.output)\n"
    '    message = "done"\n'
    '    note = f"{finished} done"\n'
    "    both = ready and finished\n"
    "    return finished, message, note, both, LIMIT\n"
)


def test_a_hunk_in_a_function_is_reverted_to_the_lines_it_removed_when_that_parses_and_changes_more_than_text(tmp_path):
    path = tmp_path / "m.py"
    old = "    finished = len(run.speeds)"
    made = mutate._reverts(
        path,
        REVERTED,
        [
            mutate.Hunk(8, 1, ("    both = (",)),
            mutate.Hunk(1, 1, ("LIMIT = 3",)),
            mutate.Hunk(5, 1, (old,)),
            mutate.Hunk(5, 2, (old,)),
            mutate.Hunk(6, 1, ('    message = "finished"',)),
            mutate.Hunk(7, 1, ('    note = f"{finished} finished"',)),
            mutate.Hunk(7, 1, ('    note = f"{run} done"',)),
            mutate.Hunk(8, 1, ("    both = ready and run",)),
            mutate.Hunk(9, 1, ("    return finished, message, note, both, LIMIT  # in the old order",)),
            mutate.Hunk(6, 1, ()),
        ],
    )
    new = "    finished = run.backend.finished(run.output)\n"
    assert [(m.lineno, m.operator, m.description, m.source, m.span, m.at_import) for m in made] == [
        (5, "revert hunk", "revert hunk", _edited(REVERTED, new, old + "\n"), (5, 5), False),
        (7, "revert hunk", "revert hunk", _edited(REVERTED, "{finished} done", "{run} done"), (7, 7), False),
        (8, "revert hunk", "revert hunk", _edited(REVERTED, "ready and finished", "ready and run"), (8, 8), False),
    ]
    for named, made in (("", 0), ("(revert hunk)", 0), ("(delete statement)", 1)):
        reason = f"  # equivalent-mutant{named}: the backend counts what the speeds counted\n"
        marked = REVERTED.replace("(run.output)\n", "(run.output)" + reason)
        assert len(mutate._reverts(path, marked, [mutate.Hunk(5, 1, (old,))])) == made


SCOPED = (
    "def f(raw):\n"
    "    config = load(raw)\n"
    "    return build(\n"
    "        config=config,\n"
    "        flow=raw,\n"
    "    )\n"
    "\n"
    "\n"
    "def g(run):\n"
    "    if run.ready and (\n"
    "        run.cgroup is None\n"
    "    ):\n"
    "        run.go()\n"
    "    while run.busy:\n"
    "        run.wait()\n"
)


def test_a_hunk_is_reverted_only_when_its_added_lines_are_one_statement_or_one_if_or_while_line_with_its_test(tmp_path):
    path = tmp_path / "m.py"
    for hunk in (
        mutate.Hunk(4, 1, ("        config=load(raw),",)),
        mutate.Hunk(3, 1, ("    return make(",)),
        mutate.Hunk(2, 2, ("    config = read(raw)",)),
        mutate.Hunk(10, 1, ("    if run.idle and (",)),
        mutate.Hunk(10, 4, ("    if run.ready:", "        run.go()")),
    ):
        assert mutate._reverts(path, SCOPED, [hunk]) == []
    made = mutate._reverts(
        path,
        SCOPED,
        [
            mutate.Hunk(2, 1, ("    config = read(raw)", "    config = check(config)")),
            mutate.Hunk(3, 4, ("    return build(config)",)),
            mutate.Hunk(14, 1, ("    while run.idle:",)),
        ],
    )
    call = "build(\n        config=config,\n        flow=raw,\n    )"
    assert [(m.lineno, m.source, m.span) for m in made] == [
        (2, _edited(SCOPED, "config = load(raw)", "config = read(raw)\n    config = check(config)"), (2, 2)),
        (3, _edited(SCOPED, call, "build(config)"), (3, 6)),
        (14, _edited(SCOPED, "while run.busy:", "while run.idle:"), (14, 14)),
    ]


def test_evidence_next_91_wrapped_the_new_line_on_three_lines_is_put_back_to_the_line_it_replaced(tmp_path):
    diff = (
        "diff --git a/src/corecycler/engine/execution.py b/src/corecycler/engine/execution.py\n"
        "--- a/src/corecycler/engine/execution.py\n"
        "+++ b/src/corecycler/engine/execution.py\n"
        "@@ -3 +3,3 @@ class Supervisor:\n"
        "-        finished = len(run.speeds)\n"
        "+        finished = self.backend.finished(\n"
        "+            run.output\n"
        "+        )\n"
    )
    source = (
        "class Supervisor:\n"
        "    def _scan(self, run):\n"
        "        finished = self.backend.finished(\n"
        "            run.output\n"
        "        )\n"
        "        return finished\n"
    )
    changes = mutate.hunks(diff)["src/corecycler/engine/execution.py"]
    built = {(mutant.lineno, mutant.source) for mutant in mutate._reverts(tmp_path / "execution.py", source, changes)}
    wrapped = "self.backend.finished(\n            run.output\n        )"
    assert (3, _edited(source, wrapped, "len(run.speeds)")) in built


def test_a_rewritten_one_line_guard_is_put_back_to_the_guard_it_replaced(tmp_path):
    source = (
        "def contain(run):\n"
        "    if run.contained is not None and run.cgroup is None:\n"
        "        run.cgroup = run.contained\n"
    )
    made = mutate._reverts(tmp_path / "m.py", source, [mutate.Hunk(2, 1, ("    if run.contained is not None:",))])
    assert [(m.lineno, m.source, m.span) for m in made] == [(2, _edited(source, " and run.cgroup is None", ""), (2, 2))]


def test_a_hunk_that_changed_only_a_variable_annotation_is_never_reverted_and_one_that_changed_code_is(tmp_path):
    path = tmp_path / "m.py"
    source = "def f(run):\n    limit: int = 2\n    return limit\n"
    assert mutate._reverts(path, source, [mutate.Hunk(2, 1, ("    limit: str = 2",))]) == []
    changed = mutate._reverts(path, source, [mutate.Hunk(2, 1, ("    limit: str = 3",))])
    assert [(m.lineno, m.source) for m in changed] == [(2, _edited(source, "limit: int = 2", "limit: str = 3"))]


def test_a_comparison_whose_sides_call_one_function_with_one_argument_compares_the_arguments():
    source = "later = _order(group) > _order(run.rerun)\nsame = self.key(a) == self.key(b)\n"
    assert _made(source, "unwrap key") == [
        (1, "unwrap _order", _edited(source, "_order(group) > _order(run.rerun)", "group > run.rerun")),
        (2, "unwrap self.key", _edited(source, "self.key(a) == self.key(b)", "a == b")),
    ]
    for kept in (
        "f(a) > g(b)",
        "f(a, 1) > f(b, 1)",
        "f(a) > f(b, 1)",
        "f(a, k=1) > f(b, k=1)",
        "f(a) > f(b, k=1)",
        "f(*a) > f(*b)",
        "f(a) > 1",
        "1 < f(a)",
        "f(a) < f(b) < f(c)",
        "f() > f()",
    ):
        assert _made(f"x = {kept}\n", "unwrap key") == []


def test_a_keyword_argument_to_a_bool_parameter_of_a_function_defined_here_is_forced_true_and_false():
    source = (
        "def run(task, *, strict: bool, retries: int, quiet: bool = False):\n"
        "    return task\n"
        "\n"
        "\n"
        "class Lane:\n"
        "    def check(self, strict: bool):\n"
        "        return strict\n"
        "\n"
        "\n"
        "def go(task, flag, other):\n"
        "    run(task, strict=flag, retries=flag, quiet=True)\n"
        "    other.run(task, strict=flag)\n"
        "    check(strict=flag)\n"
        "    helper(task, strict=flag)\n"
    )
    assert _made(source, "force argument") == sorted(
        (11, f"strict -> {value}", _edited(source, "strict=flag, retries", f"strict={value}, retries"))
        for value in (True, False)
    )


def test_evidence_next_90_a_guard_with_one_operand_dropped_is_built_at_its_line():
    source = (
        "class Supervisor:\n"
        "    def _contain(self, run):\n"
        "        if run.contained is not None and run.cgroup is None:\n"
        "            run.cgroup = run.contained\n"
    )
    dropped = _edited(source, " and run.cgroup is None", "")
    assert (3, dropped) in {(mutant.lineno, mutant.source) for mutant in _built(source, {3})}


def test_evidence_next_82_an_imported_named_set_narrowed_by_a_member_is_built_at_its_use(tmp_path):
    machine = tmp_path / "src" / "corecycler" / "tuner" / "machine"
    machine.mkdir(parents=True)
    (machine / "types.py").write_text(
        "from enum import Enum\n\n\nclass Stage(Enum):\n"
        "    STEADY = 1\n    TRANSIENT = 2\n    TIGHTEN = 3\n    ENDURANCE = 4\n    SOAK = 5\n    MEMORY = 6\n\n\n"
        "ALLCORE = frozenset({Stage.STEADY, Stage.TRANSIENT, Stage.TIGHTEN, Stage.ENDURANCE, Stage.SOAK})\n"
    )
    source = (
        "from corecycler.tuner.machine.types import ALLCORE, Stage\n"
        "\n"
        "\n"
        "def _crashed(verdict, s):\n"
        "    if (verdict.lost is not None or verdict.flow_crash) and _replay_stage(s.flow) in "
        "ALLCORE | {Stage.MEMORY}:\n"
        "        return True\n"
        "    return False\n"
    )
    built = {(mutant.lineno, mutant.source) for mutant in _built(source, {5}, machine / "session.py")}
    for member in ("TRANSIENT", "TIGHTEN", "ENDURANCE", "SOAK"):
        narrowed = f"{{m for m in ALLCORE if m != Stage.{member}}} | {{Stage.MEMORY}}"
        assert (5, _edited(source, "ALLCORE | {Stage.MEMORY}", narrowed)) in built


GRADE = (
    "class Supervisor:\n"
    "    def _grade(self, run):\n"
    "        if run.signals:\n"
    "            outcome, detail = Outcome.FAILED, run.signals\n"
    "        elif (no_work := _no_work_done(run)) is not None:\n"
    "            outcome, detail = Outcome.NO_WORK_DONE, no_work\n"
    "        elif self.must_finish_a_test and self.backend.finished(run.output) == 0:\n"
    '            outcome, detail = Outcome.STALL, "no test finished"\n'
    "        else:\n"
    '            outcome, detail = Outcome.PASS, ""\n'
    "        return outcome, detail\n"
)


def test_evidence_next_93_the_stall_arm_moved_ahead_of_no_work_done_is_built_at_its_line():
    no_work = (
        "        elif (no_work := _no_work_done(run)) is not None:\n"
        "            outcome, detail = Outcome.NO_WORK_DONE, no_work\n"
    )
    stall = (
        "        elif self.must_finish_a_test and self.backend.finished(run.output) == 0:\n"
        '            outcome, detail = Outcome.STALL, "no test finished"\n'
    )
    swapped = _edited(GRADE, no_work + stall, stall + no_work)
    assert (7, swapped) in {(mutant.lineno, mutant.source) for mutant in _built(GRADE, {7, 8})}


def test_evidence_next_91_the_line_put_back_to_the_line_it_replaced_is_built_from_its_two_line_diff(tmp_path):
    diff = (
        "diff --git a/src/corecycler/engine/execution.py b/src/corecycler/engine/execution.py\n"
        "--- a/src/corecycler/engine/execution.py\n"
        "+++ b/src/corecycler/engine/execution.py\n"
        "@@ -3 +3 @@ class Supervisor:\n"
        "-        finished = len(run.speeds)\n"
        "+        finished = self.backend.finished(run.output)\n"
    )
    source = (
        "class Supervisor:\n"
        "    def _scan(self, run):\n"
        "        finished = self.backend.finished(run.output)\n"
        "        return finished\n"
    )
    changes = mutate.hunks(diff)["src/corecycler/engine/execution.py"]
    built = {(mutant.lineno, mutant.source) for mutant in mutate._reverts(tmp_path / "execution.py", source, changes)}
    assert (3, _edited(source, "self.backend.finished(run.output)", "len(run.speeds)")) in built


def test_evidence_next_81_a_comparison_with_its_shared_key_unwrapped_is_built_at_its_line():
    source = (
        "def remaining(run):\n    return tuple(group for group in resolve(run) if _order(group) > _order(run.rerun))\n"
    )
    unwrapped = _edited(source, "_order(group) > _order(run.rerun)", "group > run.rerun")
    assert (2, unwrapped) in {(mutant.lineno, mutant.source) for mutant in _built(source, {2})}


def test_the_report_counts_each_operator_s_mutants_survivors_and_seconds_and_src_reverts_nothing(
    monkeypatch, tmp_path, capsys
):
    (tmp_path / "src").mkdir()
    staged, whole = tmp_path / "src" / "staged.py", tmp_path / "src" / "whole.py"
    for path in (staged, whole):
        path.write_text("def f(a, b):\n    return a and b\n")

    def failure(tests, timeout, root, env, writable, need_mb, most):
        written = staged.read_text() + whole.read_text()
        return None if "return b" in written or "len(" in written else "killed"

    ticks = iter(range(100, 200, 2))
    monkeypatch.setattr(mutate, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(mutate, "_failure", failure)
    targets = [(staged, [mutate.Hunk(2, 1, ("    return len(a)",))]), (whole, None)]
    assert mutate._mutate(targets, ["tests/test_m.py"], 10, tmp_path, 0, ({}, {}, {})) == 1
    out = capsys.readouterr().out
    assert "== src/staged.py (5 of 5 mutants)" in out and "== src/whole.py (4 of 4 mutants)" in out
    assert "mutants 9  killed 6  survived 3" in out
    for operator, made, survived, seconds in (
        ("delete statement", 2, 0, 4),
        ("drop operand", 4, 2, 8),
        ("revert hunk", 1, 1, 2),
        ("swap and/or", 2, 0, 4),
    ):
        assert re.search(rf"^  {operator} +made +{made}  survived +{survived} +{seconds}\.0 s$", out, re.M)
    assert "  SURVIVED src/staged.py:2  revert hunk" in out


class Flushed(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.marks: list[str] = []

    def flush(self) -> None:
        self.marks.append(self.getvalue()[-1:])
        super().flush()


def test_each_mutant_s_mark_reaches_the_reader_as_its_mutant_ends(monkeypatch, tmp_path):
    (tmp_path / "src").mkdir()
    source = tmp_path / "src" / "m.py"
    source.write_text("def f(a, b):\n    return a and b\n")
    verdicts = iter([None, "killed", f"t.py::a {mutate.fit.OVER}: 9.0 s of CPU, 1.0 s allowed", None])
    monkeypatch.setattr(mutate, "_failure", lambda *_step: next(verdicts))
    written = Flushed()
    monkeypatch.setattr(sys, "stdout", written)
    assert mutate._mutate([(source, None)], ["tests/test_m.py"], 10, tmp_path, 0, ({}, {}, {})) == 1
    assert [mark for mark in written.marks if mark in ".ST"] == ["S", ".", "T", "S"]


@pytest.mark.parametrize(
    ("output", "said"),
    [
        ("partial\nthe test selection did not finish within 60 s", "the test selection did not finish within 60 s"),
        (
            "x\nt.py::a went over its CPU budget: 9.0 s of CPU, 1.0 s allowed\n",
            "t.py::a went over its CPU budget: 9.0 s of CPU, 1.0 s allowed",
        ),
        ("E   assert 'x' in '\\nthe test selection did not finish within 60 s'", ""),
        (">       assert output.endswith('the test selection was stuck: 2 s')", ""),
        ("    t.py::a went over its CPU budget: quoted in a diff", ""),
        (
            "FAILED t.py::x - assert '\\na went over its CPU budget: 1.5 s of CPU, 1.0 s allowed\\n'",
            "",
        ),
        ("said = '\\na went over its CPU budget: 2.0 s of CPU, 1.0 s allowed\\n'", ""),
        ("___ test_x[the test selection did not finish within 60 s] ___", ""),
        (
            "the test selection was stuck: its processes used under 1% of one CPU for 60 s",
            "the test selection was stuck: its processes used under 1% of one CPU for 60 s",
        ),
        (
            "x\nt.py::a did no work: its processes used under 1% of one CPU for 60 s\n",
            "t.py::a did no work: its processes used under 1% of one CPU for 60 s",
        ),
        ("    t.py::a did no work: quoted in a diff", ""),
        (
            "x\nthe test run ended with exit 137, before pytest could report",
            "the test run ended with exit 137, before pytest could report",
        ),
        ("E   assert 'the test run ended with exit 137, before pytest could report' == ''", ""),
        ("1 failed", ""),
    ],
)
def test_a_hung_line_is_one_fit_wrote_and_never_a_test_quoting_one(output, said):
    assert mutate.reported_hang(output) == said

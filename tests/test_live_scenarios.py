from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from corecycler.config.paths import user_home

SCRIPTS = Path(__file__).parent.parent / "scripts"
SCRIPT = SCRIPTS / "live_scenarios.py"
LAUNCHER = SCRIPTS / "run_live_scenario.sh"


@pytest.fixture
def scenarios():
    spec = importlib.util.spec_from_file_location("live_scenarios", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ran(scenarios, monkeypatch, *args: str, scenario=lambda _args: None) -> list[Path]:
    """The homes the scenario saw when the script ran with these arguments."""
    seen = []

    def runs(given):
        seen.append(user_home())
        scenario(given)

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "doctor", *args])
    monkeypatch.setitem(scenarios.SCENARIOS, "doctor", runs)
    monkeypatch.setattr("corecycler.main.setup_logging", lambda: None)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    assert scenarios.main() == 0
    return seen


def test_a_scenario_runs_in_the_home_it_is_given_and_makes_it(scenarios, monkeypatch, tmp_path):
    given = tmp_path / "new" / "home"
    monkeypatch.setenv("HOME", str(tmp_path / "other"))
    assert ran(scenarios, monkeypatch, "--home", str(given)) == [given]
    assert given.is_dir()


@pytest.mark.parametrize("named", ["given", "caller"])
def test_a_scenario_refuses_sudo_since_the_app_then_uses_the_calling_user_s_home(
    scenarios, monkeypatch, tmp_path, capsys, named
):
    monkeypatch.setenv("HOME", str(tmp_path / "root"))
    monkeypatch.setenv("SUDO_USER", "caller")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit) as refused:
        ran(scenarios, monkeypatch, "--home", str(tmp_path / named))
    assert refused.value.code == 2
    assert "run this without sudo" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(("uid", "called_by"), [(1000, "caller"), (0, None)], ids=["left sudo again", "root itself"])
def test_a_scenario_that_does_not_run_under_sudo_runs(scenarios, monkeypatch, tmp_path, uid, called_by):
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    monkeypatch.delenv("SUDO_USER", raising=False)
    if called_by:
        monkeypatch.setenv("SUDO_USER", called_by)
    assert ran(scenarios, monkeypatch, "--home", str(tmp_path)) == [tmp_path]


def test_a_scenario_without_a_home_named_runs_in_the_one_its_environment_sets(scenarios, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ran(scenarios, monkeypatch) == [tmp_path]


@pytest.mark.parametrize("named", [True, False], ids=["named", "from the environment"])
def test_a_scenario_refuses_the_user_s_own_home_since_it_writes_settings_there(
    scenarios, monkeypatch, tmp_path, capsys, named
):
    own = tmp_path / "own"
    own.mkdir()
    link = tmp_path / "link"
    link.symlink_to(own)
    monkeypatch.setattr(scenarios.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(own)))
    monkeypatch.setenv("HOME", str(tmp_path / "other") if named else str(link))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "doctor", *(["--home", str(link)] if named else [])])
    monkeypatch.setitem(scenarios.SCENARIOS, "doctor", lambda _args: pytest.fail("the scenario ran"))
    with pytest.raises(SystemExit) as refused:
        scenarios.main()
    assert refused.value.code == 2
    assert "the scenarios overwrite the settings of the home they run in: name another with --home" in (
        capsys.readouterr().err
    )
    assert list(own.iterdir()) == []


@pytest.mark.parametrize("ends", ["by itself", "with an error"])
def test_the_watchdog_ends_with_its_scenario_and_kills_no_process_after_it(scenarios, monkeypatch, tmp_path, ends):
    before = threading.enumerate()
    watched = []

    def scenario(_args):
        watched.extend(thread for thread in threading.enumerate() if thread not in before)
        if ends == "with an error":
            raise RuntimeError("the scenario broke")

    with pytest.raises(RuntimeError) if ends == "with an error" else contextlib.nullcontext():
        ran(scenarios, monkeypatch, "--home", str(tmp_path), "--watchdog", "600", scenario=scenario)
    assert len(watched) == 1
    assert threading.enumerate() == before


STUBBORN = """
import os, runpy, subprocess, sys, time
sys.argv = [sys.argv[1], "doctor", *sys.argv[2:]]
module = runpy.run_path(sys.argv[0], run_name="live_scenarios")
def scenario(args):
    child = subprocess.Popen([f"{args.home}/stress-ng", "-c", "import time; time.sleep(60)"], start_new_session=True)
    print(child.pid, flush=True)
    while True:
        time.sleep(0.02)
module["SCENARIOS"]["doctor"] = scenario
sys.exit(module["main"]())
"""


@pytest.mark.parametrize("by", ["a signal", "its watchdog"])
def test_a_scenario_told_to_end_or_past_its_time_ends_its_own_stress_processes_first(tmp_path, by):
    (tmp_path / "stress-ng").symlink_to(sys.executable)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "QT_QPA_PLATFORM": "offscreen"}
    given = ["--home", str(tmp_path), "--watchdog", "600" if by == "a signal" else "3"]
    running = subprocess.Popen(
        [sys.executable, "-c", STUBBORN, str(SCRIPT), *given], stdout=subprocess.PIPE, text=True, env=env
    )
    stressing = int(running.stdout.readline())
    if by == "a signal":
        assert Path(f"/proc/{stressing}").exists()
        running.send_signal(signal.SIGTERM)
    assert running.wait(20) == (128 + signal.SIGTERM if by == "a signal" else -signal.SIGKILL)
    deadline = time.monotonic() + 20
    while Path(f"/proc/{stressing}").exists() and "Z" not in Path(f"/proc/{stressing}/stat").read_text().split()[2]:
        assert time.monotonic() < deadline, "the stress process outlived its scenario"
        time.sleep(0.02)


class Stopped:
    """A window whose run is stopped while its first core is under test."""

    def __init__(self) -> None:
        self.running = False
        self.window = SimpleNamespace(
            _status_msg=SimpleNamespace(text=lambda: "Stopped by the user"), close=lambda: None
        )

    def pump(self, _seconds: float) -> None:
        pass

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    def worker_running(self) -> bool:
        return self.running


@pytest.mark.parametrize(
    ("cores", "failed"),
    [
        ([], []),
        ([{"core_id": 4, "passed": 0, "error_type": "cut_short"}], []),
        ([{"core_id": 4, "passed": 1, "error_type": None}], ["no_invented_pass_for_interrupted_core"]),
        (
            [{"core_id": 4, "passed": 0, "error_type": "cut_short"}, {"core_id": 5, "passed": 1, "error_type": None}],
            ["no_invented_pass_for_interrupted_core"],
        ),
    ],
    ids=["none recorded", "no verdict", "an invented pass", "an invented pass beside none"],
)
def test_a_pass_recorded_for_a_run_stopped_in_its_first_core_fails_the_stop_scenario(
    scenarios, monkeypatch, tmp_path, cores, failed
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(scenarios, "GuiDriver", Stopped)
    monkeypatch.setattr(scenarios, "history_rows", lambda: [{"id": 1, "status": "stopped", "cores": cores}])
    monkeypatch.setattr(scenarios, "app_log_critical_lines", list)
    scenarios.scenario_gui_stop(SimpleNamespace(backend="mprime", threads=1, cores=[4, 5], after=8.0))
    assert [said.split(":")[0] for said in scenarios.FAILURES] == failed


@pytest.fixture
def launched(tmp_path):
    """The launcher run with stand-ins for every program it reaches outside itself."""

    def run(running: str = "") -> tuple[dict, list[str]]:
        shell, tools, runtime, called = shutil.which("bash"), tmp_path / "bin", tmp_path / "run", tmp_path / "called"
        for folder in (tools, runtime):
            folder.mkdir()
        verdict = json.dumps({"verdict": "PASS"})
        said = {
            "nix": f"[ \"$1\" = build ] && echo /nix/store/x-full || echo '{verdict}'",
            "nix-store": "printf '%s\\n' /nix/store/a-mprime-31 /nix/store/b-y-cruncher-1 /nix/store/c-stress-ng-1 "
            "/nix/store/d-stressapptest-1",
            "pgrep": f'for word in "$@"; do grep -qxE -- "$word" <<<"{running}" && exit 0; done; exit 1',
            "pkill": "exit 0",
            "killall": "exit 0",
        }
        for name, does in said.items():
            tool = tools / name
            tool.write_text(f'#!{shell}\necho "{name} $*" >>{called}\n{does}\n')
            tool.chmod(0o755)
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "XDG_RUNTIME_DIR": str(runtime)}
        env.pop("RESULT", None)
        subprocess.run([shell, str(LAUNCHER), "gui-run"], env=env, check=False, timeout=60)
        return json.loads((runtime / "cc-result.json").read_text()), called.read_text().splitlines()

    return run


def test_the_launcher_ends_no_program_by_its_name(launched):
    verdict, called = launched()
    assert verdict == {"verdict": "PASS"}
    assert [line for line in called if line.startswith(("pkill", "killall"))] == []


@pytest.mark.parametrize("tool", ["mprime", "stress-ng", "stress-ng-cpu", "stressapptest", "lib/y-cruncher"])
def test_the_launcher_starts_nothing_beside_a_stress_tool_that_already_runs(launched, tool):
    verdict, called = launched(tool)
    assert verdict == {"verdict": "ABORT", "reason": "a stress process is already running"}
    assert {line.split()[0] for line in called} == {"nix", "pgrep"}

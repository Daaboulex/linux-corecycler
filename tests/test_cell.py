from __future__ import annotations

import importlib.util
import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).parent.parent / "scripts"
cell = sys.modules["cell"]
_spec = importlib.util.spec_from_file_location("fit", SCRIPTS / "fit.py")
fit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = fit
_spec.loader.exec_module(fit)
_mutate_spec = importlib.util.spec_from_file_location("mutate", SCRIPTS / "mutate.py")
mutate = importlib.util.module_from_spec(_mutate_spec)
sys.modules[_mutate_spec.name] = mutate
_mutate_spec.loader.exec_module(mutate)

ROOMY = {"MemTotal": 32000, "MemAvailable": 30000}
REACHED = "is reachable through the user's or a group's rights"


def test_the_suite_itself_runs_in_a_cell_that_reaches_nothing_of_its_user():
    assert (os.environ.get(cell.INSIDE), cell.problem()) == ("1", None)


class Started:
    def __init__(self, line, **_):
        self.line, self.pid, self.returncode = line, 0, 0

    def poll(self):
        return self.returncode


@pytest.mark.parametrize(("inside", "wrapped"), [(False, True), (True, False)])
def test_fit_puts_a_step_in_a_cell_only_when_it_is_not_in_one_already(monkeypatch, tmp_path, inside, wrapped):
    started = []
    monkeypatch.setattr(fit.subprocess, "Popen", lambda line, **kw: started.append(Started(line)) or started[-1])
    monkeypatch.setattr(fit, "_memory", lambda: ROOMY)
    monkeypatch.setattr(fit, "_tree", lambda pid: [pid])
    env = {key: value for key, value in os.environ.items() if key != cell.INSIDE}
    with tempfile.TemporaryFile("w+") as sink:
        fit._step(["true"], tmp_path, {**env, **({cell.INSIDE: "1"} if inside else {})}, 60, sink)
    assert (started[0].line[0] == "bwrap", started[0].line[-1]) == (wrapped, "true")


def test_a_file_is_privileged_when_only_its_owner_or_group_bits_let_this_process_in(tmp_path, monkeypatch):
    for name, mode in (
        ("owner_rw", 0o600),
        ("owner_w", 0o644),
        ("world_rw", 0o666),
        ("world_r", 0o444),
        ("42/inside", 0o600),
        ("self/mine", 0o600),
        ("thread-self/mine", 0o600),
        ("sub/kept", 0o600),
        ("sub/7/deep", 0o600),
        ("gone", 0o600),
        ("lone/gone", 0o600),
    ):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
        (tmp_path / name).chmod(mode)
    (tmp_path / "link").symlink_to(tmp_path / "owner_rw")
    lstat = Path.lstat
    monkeypatch.setattr(cell.Path, "lstat", lambda path: lstat(path / "missing" if path.name == "gone" else path))
    skipping = sorted(path.name for path in cell.privileged(tmp_path, skip_processes=True))
    assert skipping == ["deep", "kept", "owner_rw", "owner_w"]
    assert cell.privileged(tmp_path / "lone") == []
    every = sorted(path.name for path in cell.privileged(tmp_path))
    assert every == ["deep", "inside", "kept", "mine", "mine", "owner_rw", "owner_w"]


def fake_root(root, root_options="ro", home_type="tmpfs"):
    (root / "proc/self/ns").mkdir(parents=True)
    (root / "proc/self/ns/pid").write_text("")
    (root / "proc/self/mountinfo").write_text(
        f"1 0 0:1 / / {root_options},nosuid shared:1 - overlay none rw\n"
        f"2 1 0:2 / /home/someone rw,nosuid shared:2 - {home_type} none rw\n"
    )
    for folder in ("dev", "sys", "run", "tmp"):
        (root / folder).mkdir()
    return root


def granted(root, name, mode):
    (root / name).write_text("")
    (root / name).chmod(mode)
    return root


def node(root, name, mode):
    os.mkfifo(root / name)
    (root / name).chmod(mode)
    return root


@pytest.mark.parametrize(
    ("build", "named"),
    [
        (lambda root: fake_root(root, root_options="rw"), "the root is writable"),
        (lambda root: fake_root(root, home_type="btrfs"), "HOME /home/someone is not a fresh tmpfs"),
        (lambda root: node(fake_root(root), "dev/i2c-0", 0o660), f"dev/i2c-0 {REACHED}"),
        (lambda root: granted(fake_root(root), "sys/smu_args", 0o620), f"sys/smu_args {REACHED}"),
        (lambda root: granted(fake_root(root), "proc/sysrq-trigger", 0o220), f"proc/sysrq-trigger {REACHED}"),
    ],
)
def test_the_first_reach_outside_a_cell_is_named(tmp_path, monkeypatch, build, named):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    assert cell.problem(build(tmp_path)).endswith(named)


def test_the_machine_s_own_pid_namespace_is_named_first(tmp_path):
    root = fake_root(tmp_path, root_options="rw")
    namespace = (root / "proc/self/ns/pid").stat().st_ino
    assert cell.problem(root, initial=namespace) == "this process is in the machine's own PID namespace"


def test_shared_memory_the_cell_s_own_processes_made_under_dev_reaches_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    root = fake_root(tmp_path)
    (root / "dev/shm").mkdir()
    assert cell.problem(granted(root, "dev/shm/sem.mp-x", 0o600)) is None


def test_a_process_s_own_entries_under_proc_reach_nothing_outside(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    root = fake_root(tmp_path)
    (root / "proc/42").mkdir()
    assert cell.problem(granted(root, "proc/42/environ", 0o400)) is None


@pytest.mark.parametrize("home", ["/other", "/home/someoneelse"])
def test_a_home_outside_the_fresh_tmpfs_is_named(tmp_path, monkeypatch, home):
    monkeypatch.setenv("HOME", home)
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    assert cell.problem(fake_root(tmp_path)) == f"HOME {home} is not a fresh tmpfs"


@pytest.mark.parametrize(("under", "over", "named"), [("btrfs", "tmpfs", None), ("tmpfs", "btrfs", "HOME")])
def test_the_home_is_judged_by_the_mount_on_top(tmp_path, monkeypatch, under, over, named):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    root = fake_root(tmp_path, home_type=under)
    with (root / "proc/self/mountinfo").open("a") as mounts:
        mounts.write(f"3 1 0:3 / /home/someone rw shared:3 - {over} none rw\n")
    found = cell.problem(root)
    assert found is None if named is None else found.startswith(named)


def test_the_longest_mount_holding_the_home_wins_over_a_later_shorter_one(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    root = fake_root(tmp_path)
    with (root / "proc/self/mountinfo").open("a") as mounts:
        mounts.write("3 1 0:3 / /home rw,nosuid shared:3 - btrfs none rw\n")
    assert cell.problem(root) is None


def test_a_cell_root_with_nothing_reachable_has_no_problem(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    assert cell.problem(fake_root(tmp_path)) is None


def test_a_network_or_a_socket_beyond_the_cell_is_named(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    root = fake_root(tmp_path)
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo"), (2, "eth0")])
    assert cell.problem(root) == "a network beyond loopback is reachable: eth0"
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    (root / "run/user").mkdir()
    bus = socket.socket(socket.AF_UNIX)
    bus.bind(str(root / "run/user/bus"))
    try:
        assert cell.problem(root) == f"a socket is reachable: {root / 'run/user/bus'}"
    finally:
        bus.close()
        (root / "run/user/bus").unlink()


def base(grants=""):
    return [
        *("bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--setenv", cell.INSIDE, "1"),
        *("--setenv", cell.GRANTED, grants),
        *("--ro-bind", "/", "/", "--proc", "/proc", "--ro-bind", "/proc/sys", "/proc/sys", "--dev", "/dev"),
    ]


BASE = base()


def masked(base, skip_processes=False):
    assert (base, skip_processes) == (Path("/proc"), True)
    return [Path("/proc/sysrq-trigger")]


def test_the_cell_hides_the_home_and_shows_back_only_the_program_folders_under_it_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr(cell, "privileged", masked)
    home, work = tmp_path / "home", tmp_path / "home" / "repo"
    for folder in (home / "bin", work / "scripts"):
        folder.mkdir(parents=True)
    env = {"HOME": str(home), "XDG_RUNTIME_DIR": "/run/user/7", "PATH": f"{home / 'bin'}:{home / 'gone'}:/usr/bin"}
    line = cell.command(["true"], {**env, "PYTHONPATH": f"{work / 'scripts'}:{home}"}, [work])
    hidden = [
        part
        for folder in ("/sys", "/run", "/nix/var/nix/daemon-socket", "/tmp", str(home))
        if Path(folder).is_dir()
        for part in ("--tmpfs", folder)
    ]
    assert line == [
        *BASE,
        *hidden,
        *("--perms", "0700", "--dir", "/run/user/7"),
        *("--ro-bind", "/dev/null", "/proc/sysrq-trigger"),
        *("--ro-bind", str(home / "bin"), str(home / "bin")),
        *("--ro-bind", str(work / "scripts"), str(work / "scripts")),
        *("--bind", str(work), str(work), "--", "true"),
    ]


def test_a_cell_without_a_home_or_a_runtime_folder_makes_neither(tmp_path, monkeypatch):
    monkeypatch.setattr(cell, "privileged", masked)
    home = tmp_path / "none"
    line = cell.command(["true"], {"HOME": str(home), "PATH": f"{home / 'bin'}"}, [tmp_path])
    hidden = [
        part
        for folder in ("/sys", "/run", "/nix/var/nix/daemon-socket", "/tmp")
        if Path(folder).is_dir()
        for part in ("--tmpfs", folder)
    ]
    assert line == [
        *BASE,
        *hidden,
        "--ro-bind",
        "/dev/null",
        "/proc/sysrq-trigger",
        "--bind",
        str(tmp_path),
        str(tmp_path),
        "--",
        "true",
    ]


def test_no_contract_test_is_collected_in_a_cell():
    probes = ["tests/test_containment_live.py", "tests/test_hardware_contracts.py"]
    _, output = fit.run(["--collect-only", "-q", *probes], 120, SCRIPTS.parent)
    assert "no tests collected" in output, output
    assert "deselected" in output


def test_a_process_inside_a_cell_is_named_by_its_status_but_never_the_cell_s_init():
    assert fit.nested(b"Name:\tpytest\nNSpid:\t812\t2\n") is True
    assert fit.nested(b"Name:\tbwrap\nNSpid:\t811\t1\n") is False
    assert fit.nested(b"Name:\tbwrap\nNSpid:\t810\n") is False


class Cell:
    def __init__(self, ends):
        self.pid, self.ends, self.waited = 500, ends, []

    def wait(self, timeout=None):
        self.waited.append(timeout)
        if timeout is not None and not self.ends:
            raise subprocess.TimeoutExpired("bwrap", timeout)


def signalled(monkeypatch, gone=()):
    sent = []

    def kill(pid, number):
        sent.append(("kill", pid, number))
        if pid in gone:
            raise ProcessLookupError(pid)

    monkeypatch.setattr(
        fit, "os", SimpleNamespace(kill=kill, killpg=lambda pid, number: sent.append(("killpg", pid, number)))
    )
    return sent


STATUS = {
    500: b"NSpid:\t500\n",
    501: b"NSpid:\t501\t1\n",
    502: b"NSpid:\t502\t2\n",
    503: b"NSpid:\t503\t3\t1\n",
    504: b"NSpid:\t504\t9\t4\n",
}


def status(pid):
    if pid == 505:
        raise FileNotFoundError(pid)
    return STATUS[pid]


@pytest.mark.parametrize("ends", [True, False])
def test_a_cell_is_stopped_by_asking_each_process_inside_it_but_an_init_and_then_by_killing_the_cell(monkeypatch, ends):
    monkeypatch.setattr(fit, "_tree", lambda pid: [500, 501, 502, 503, 504, 505])
    monkeypatch.setattr(fit, "_status", status)
    sent = signalled(monkeypatch, gone={502})
    child = Cell(ends)
    fit._stop(child, celled=True)
    asked = [("kill", 502, signal.SIGTERM), ("kill", 504, signal.SIGTERM)]
    assert sent == asked + ([] if ends else [("killpg", 500, signal.SIGKILL)])
    assert child.waited == [fit.GRACE_S] + ([] if ends else [None])


@pytest.mark.parametrize("ends", [True, False])
def test_a_step_run_inside_a_cell_is_stopped_through_its_own_group(monkeypatch, ends):
    sent = signalled(monkeypatch)
    fit._stop(Cell(ends), celled=False)
    assert sent == [("killpg", 500, signal.SIGTERM)] + ([] if ends else [("killpg", 500, signal.SIGKILL)])


def test_a_stopped_step_keeps_its_own_output_and_adds_each_stack_file_after_it(monkeypatch, tmp_path):
    ready = tmp_path / "ready"
    monkeypatch.setattr(fit, "IDLE_S", 7200.0)
    monkeypatch.setattr(fit, "_memory", lambda: ROOMY)
    monkeypatch.setattr(
        fit, "time", SimpleNamespace(monotonic=lambda: 100.0 if ready.exists() else 0.0, sleep=lambda s: None)
    )
    writes = (
        "import os, time\nfrom pathlib import Path\nprint('head' * 50, flush=True)\n"
        f"Path(os.environ[{fit.STACKS!r}], '7.txt').write_text('tail')\nPath({str(ready)!r}).touch()\ntime.sleep(60)\n"
    )
    with tempfile.TemporaryFile("w+") as sink:
        assert fit._step([sys.executable, "-c", writes], tmp_path, None, 30, sink)[0] == "late"
        sink.seek(0)
        assert sink.read() == "head" * 50 + "\n" + "\ntail"


def test_each_process_of_a_step_writes_its_stack_to_a_file_of_its_own_only_it_can_read(tmp_path):
    env = fit._watched({**os.environ, fit.STACKS: str(tmp_path)})
    shows = (
        "import os, stat, types, fit_watch\nfit_watch.pytest_configure(types.SimpleNamespace(stash={}))\n"
        "print([(name, oct(stat.S_IMODE(os.stat(os.path.join(os.environ['FIT_STACKS'], name)).st_mode)))"
        " for name in os.listdir(os.environ['FIT_STACKS'])] == [(f'{os.getpid()}.txt', '0o600')])\n"
    )
    ran = subprocess.run([sys.executable, "-c", shows], env=env, capture_output=True, text=True, timeout=60)
    assert ran.stdout == "True\n", ran.stderr


def test_the_mutation_baseline_lets_its_steps_write_the_coverage_it_reads_back(monkeypatch, tmp_path, capsys):
    seen = {}

    def outcome(tests, timeout, root, extra, env, writable):
        seen.update(data=Path(env["COVERAGE_FILE"]), writable=writable)
        return False, "red"

    monkeypatch.setattr(mutate, "_outcome", outcome)
    assert mutate._baseline(["tests/test_x.py"], 10, tmp_path) is None
    assert seen["data"].parent in seen["writable"]


def test_under_dev_only_a_node_counts_and_a_regular_file_never_does(tmp_path):
    granted(tmp_path, "sem.mp-x", 0o600)
    node(tmp_path, "i2c-0", 0o660)
    assert [path.name for path in cell.privileged(tmp_path, nodes=True)] == ["i2c-0"]
    assert sorted(path.name for path in cell.privileged(tmp_path)) == ["i2c-0", "sem.mp-x"]


class Polled:
    def __init__(self, polls):
        self.pid, self.returncode, self.polls = 0, 0, iter(polls)

    def poll(self):
        return next(self.polls)


@pytest.mark.parametrize(("polls", "readings", "lowest"), [([0], [30000], 30000), ([None, 0], [12000, 30000], 12000)])
def test_a_step_gives_the_lowest_free_memory_it_read_or_else_the_free_memory_at_its_end(
    monkeypatch, tmp_path, polls, readings, lowest
):
    infos = iter({"MemTotal": 32000, "MemAvailable": value} for value in readings)
    monkeypatch.setattr(fit, "_memory", lambda: next(infos))
    monkeypatch.setattr(fit.subprocess, "Popen", lambda line, **kw: Polled(polls))
    monkeypatch.setattr(fit, "_tree", lambda pid: [pid])
    with tempfile.TemporaryFile("w+") as sink:
        assert fit._step(["true"], tmp_path, dict(os.environ), 60, sink) == ("done", 0, 0, lowest)


def test_a_probe_cell_names_its_grants_and_binds_what_each_reaches_in_one_order_whatever_was_asked(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(cell, "privileged", masked)
    line = cell.command(["true"], {"HOME": str(tmp_path / "none")}, [tmp_path], ("tools", "smu", "sys"))
    hidden = [
        part
        for folder in ("/sys", "/run", "/nix/var/nix/daemon-socket", "/tmp")
        if Path(folder).is_dir()
        for part in ("--tmpfs", folder)
    ]
    assert line == [
        *base("sys,smu,tools"),
        *hidden,
        *("--ro-bind", "/dev/null", "/proc/sysrq-trigger"),
        *("--ro-bind", "/sys", "/sys", "--bind-try", cell.SMU, cell.SMU),
        *("--bind", str(tmp_path), str(tmp_path), "--", "true"),
    ]
    with pytest.raises(ValueError, match="--grant names what no cell grants: session"):
        cell.command(["true"], {}, [], ("session",))


@pytest.mark.parametrize(("value", "grants"), [("", ()), ("sys", ("sys",)), ("sys,smu", ("sys", "smu"))])
def test_the_grants_a_cell_was_given_are_read_from_its_environment(value, grants):
    assert cell.granted({cell.GRANTED: value}) == grants
    assert cell.granted({}) == ()


def test_a_grant_no_cell_gives_is_refused_where_the_grants_are_read():
    with pytest.raises(ValueError, match="CORECYCLER_GRANTS names what no cell grants: session, gpu"):
        cell.granted({cell.GRANTED: "sys,session,gpu"})


@pytest.mark.parametrize(("grants", "named"), [((), True), (("sys",), False), (("smu",), False), (("tools",), True)])
def test_a_granted_reach_is_no_problem_and_an_ungranted_one_is(tmp_path, monkeypatch, grants, named):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    root = fake_root(tmp_path)
    (root / cell.SMU.lstrip("/")).mkdir(parents=True)
    found = cell.problem(granted(root, f"{cell.SMU.lstrip('/')}/smu_args", 0o620), grants=grants)
    assert (found is not None and found.endswith(f"smu_args {REACHED}")) is named


@pytest.mark.parametrize(("grants", "collected"), [("sys", 1), ("sys,smu", 3)])
def test_a_probe_run_collects_the_contract_tests_whose_grants_it_was_given(grants, collected):
    env = {**os.environ, cell.GRANTED: grants}
    _, output = fit.run(["--collect-only", "-q", "tests/test_hardware_contracts.py"], 120, SCRIPTS.parent, env)
    assert f"{collected}/5 tests collected" in output, output


def test_a_probe_run_collects_no_test_that_is_not_a_contract_test():
    env = {**os.environ, cell.GRANTED: "sys,smu"}
    _, output = fit.run(["--collect-only", "-q", "tests/test_smu_driver.py"], 120, SCRIPTS.parent, env)
    assert "deselected" in output and "::" not in output, output


@pytest.mark.parametrize(("fixture", "named"), [("contract_unknown.py", "('gpu',)"), ("contract_bare.py", "()")])
def test_a_contract_test_naming_no_grant_or_one_no_cell_knows_stops_the_collection(fixture, named):
    _, output = fit.run(["--collect-only", "-q", f"tests/fixtures/{fixture}"], 120, SCRIPTS.parent)
    assert f"is a contract test naming {named}: it names the grants it needs" in output, output


def test_fit_hands_its_grants_to_the_cell(monkeypatch):
    asked = []
    monkeypatch.setattr(
        fit, "run", lambda args, timeout, cwd, most, grants: asked.append((args, most, grants)) or (True, "")
    )
    monkeypatch.setattr(sys, "argv", ["fit.py", "--grant", "sys", "--grant", "smu", "--", "-m", "contract"])
    assert fit.main() == 0
    assert asked == [(["-m", "contract"], None, ("sys", "smu"))]


def test_a_tools_probe_runs_on_one_worker_under_the_shared_lock_and_refuses_while_another_holds_it(monkeypatch, capsys):
    from corecycler.engine.heavy_test_lock import heavy_test_holder, take_heavy_test_lock

    asked = []

    def run(args, timeout, cwd, most, grants):
        asked.append((most, grants, (heavy_test_holder() or "").partition(" ")[0]))
        return True, ""

    monkeypatch.setattr(fit, "run", run)
    monkeypatch.setattr(sys, "argv", ["fit.py", "--grant", "tools", "--", "-m", "contract"])
    assert fit.main() == 0
    with take_heavy_test_lock("corecycler-gui"):
        assert fit.main() == 4
        held = f"another heavy test holds the shared lock: {heavy_test_holder()}"
        assert capsys.readouterr().err == f"fit: {held}, and a tools probe runs only alone\n"
        monkeypatch.setattr(sys, "argv", ["fit.py", "--grant", "sys", "--", "-m", "contract"])
        assert fit.main() == 0
    assert asked == [(1, ("tools",), "corecycler-tests"), (None, ("sys",), "corecycler-gui")]


def test_a_socket_of_the_nix_daemon_is_named(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setattr(cell.socket, "if_nameindex", lambda: [(1, "lo")])
    root = fake_root(tmp_path)
    (root / "nix/var/nix/daemon-socket").mkdir(parents=True)
    monkeypatch.chdir(root / "nix/var/nix/daemon-socket")
    daemon = socket.socket(socket.AF_UNIX)
    daemon.bind("socket")
    try:
        assert cell.problem(root) == f"a socket is reachable: {root / 'nix/var/nix/daemon-socket/socket'}"
    finally:
        daemon.close()
        (root / "nix/var/nix/daemon-socket/socket").unlink()

"""The cell every test step runs in: a bubblewrap sandbox the kernel enforces.

Inside a cell a step has its own PID namespace, the root read-only, a fresh tmpfs for HOME, /tmp,
/run and the nix daemon's socket folder, an empty /sys, a minimal /dev, no network but loopback,
and every file it could reach only through its user's or groups' rights hidden. It writes only
the folders it is given. When the step's command ends, or the cell is killed, the kernel ends
every process it started.
A cell names itself in CORECYCLER_CELL; a cell cannot start another inside it, because the kernel
mounts a fresh /proc only where the one in place hides nothing, and a cell's hides the sysrq
trigger.

problem() names the first thing a process can still reach outside a cell; conftest refuses to
run while it names anything. Under /dev only nodes count: a regular file there is shared memory
the cell's own processes made.

A probe of the real machine runs in a cell given grants, each the least reach its tests need:
sys shows /sys read-only, smu the SMU mailbox, which the driver opens read-only, and tools only
opts in, the packaged tools being on PATH already. Grants apply in that order whatever order
they were asked in, so /sys never covers the mailbox. Every cell names its grants in
CORECYCLER_GRANTS, empty when it has none, so a value the caller exported never reaches it; a
cell given grants runs only the contract tests whose grants it was given. msr, root and session
name a reach no cell gives: raw MSR access, root and the session's own systemd do not survive
the user namespace, so a test that names one runs in no cell.
"""

from __future__ import annotations

import os
import socket
import stat
from pathlib import Path

INITIAL_PID_NAMESPACE = 0xEFFFFFFC  # equivalent-mutant: PROC_PID_INIT_INO, which no process inside a cell can see
SOCKETS = ("/run", "/nix/var/nix/daemon-socket")
HIDDEN = (*SOCKETS, "/tmp")
INSIDE = "CORECYCLER_CELL"
GRANTED = "CORECYCLER_GRANTS"
SMU = "/sys/kernel/ryzen_smu_drv"
GRANTS = {"sys": [("--ro-bind", "/sys", "/sys")], "smu": [("--bind-try", SMU, SMU)], "tools": []}
REACH = {"sys": "/sys", "smu": SMU, "tools": None}
NEVER = ("msr", "root", "session")


def _granted(mode: int, path: Path) -> bool:
    asked = [(os.R_OK, stat.S_IROTH), (os.W_OK, stat.S_IWOTH)]
    return any(os.access(path, flag) and not mode & world for flag, world in asked)


def privileged(
    base: Path, skip_processes: bool = False, nodes: bool = False, pruned: frozenset[Path] = frozenset()
) -> list[Path]:
    found = []
    for folder, names, files in os.walk(base):
        if Path(folder) in pruned:
            names[:] = []
            continue
        if skip_processes and Path(folder) == base:
            names[:] = [name for name in names if not name.isdigit() and name not in ("self", "thread-self")]
        for name in files:
            path = Path(folder, name)
            try:
                mode = path.lstat().st_mode
            except OSError:
                continue
            if not (nodes and stat.S_ISREG(mode)) and _granted(mode, path):
                found.append(path)
    return found


def _mounts(root: Path) -> list[tuple[str, str, str]]:
    found = []
    for line in (root / "proc/self/mountinfo").read_text().splitlines():
        fields, _, after = line.partition(" - ")
        parts = fields.split()
        found.append((parts[4], parts[5].split(",")[0], after.split()[0]))
    return found


def _under(path: str, top: str) -> bool:
    return path.startswith(top.rstrip("/") + "/")


def _mount_of(path: str, mounts: list[tuple[str, str, str]]) -> tuple[str, str, str]:
    held = [(len(mount[0]), at, mount) for at, mount in enumerate(mounts) if path == mount[0] or _under(path, mount[0])]
    return max(held)[2]


def _known(names: tuple[str, ...], named_by: str) -> tuple[str, ...]:
    unknown = [name for name in names if name not in GRANTS]
    if unknown:
        raise ValueError(f"{named_by} names what no cell grants: {', '.join(unknown)}")
    return tuple(sorted(names, key=list(GRANTS).index))


def granted(env: dict) -> tuple[str, ...]:
    return _known(tuple(filter(None, env.get(GRANTED, "").split(","))), GRANTED)


def problem(root: Path = Path("/"), initial: int = INITIAL_PID_NAMESPACE, grants: tuple[str, ...] = ()) -> str | None:
    if (root / "proc/self/ns/pid").stat().st_ino == initial:
        return "this process is in the machine's own PID namespace"
    mounts = _mounts(root)
    if [m for m in mounts if m[0] == "/"][-1][1] != "ro":
        return "the root is writable"
    home = os.environ.get("HOME", "/")
    if _mount_of(home, mounts)[2] != "tmpfs":
        return f"HOME {home} is not a fresh tmpfs"
    others = [name for _, name in socket.if_nameindex() if name != "lo"]
    if others:
        return f"a network beyond loopback is reachable: {', '.join(others)}"
    for top in SOCKETS:
        for folder, _, files in os.walk(root / top.lstrip("/")):
            sockets = [name for name in files if stat.S_ISSOCK(Path(folder, name).lstat().st_mode)]
            if sockets:
                return f"a socket is reachable: {Path(folder, sockets[0])}"
    devices = privileged(root / "dev", nodes=True)
    given = frozenset(root / REACH[grant].lstrip("/") for grant in grants if REACH[grant] is not None)
    sysfs = privileged(root / "sys", pruned=given)
    for reached in (devices, sysfs, privileged(root / "proc", skip_processes=True)):
        if reached:
            return f"{reached[0]} is reachable through the user's or a group's rights"
    return None


def _hidden_by_cell(path: str, home: str | None) -> bool:
    tops = (*HIDDEN, *filter(None, (home,)))
    return path not in tops and any(_under(path, top) for top in tops)


def command(argv: list[str], env: dict, writable: list[Path], grants: tuple[str, ...] = ()) -> list[str]:
    home = env.get("HOME")
    ordered = _known(grants, "--grant")
    line = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--setenv", INSIDE, "1"]
    line += ["--setenv", GRANTED, ",".join(ordered)]
    line += ["--ro-bind", "/", "/", "--proc", "/proc", "--ro-bind", "/proc/sys", "/proc/sys", "--dev", "/dev"]
    for folder in ("/sys", *HIDDEN, *filter(None, (home,))):
        if Path(folder).is_dir():
            line += ["--tmpfs", folder]
    runtime = env.get("XDG_RUNTIME_DIR")
    if runtime:
        line += ["--perms", "0700", "--dir", runtime]
    for path in privileged(Path("/proc"), skip_processes=True):
        line += ["--ro-bind", "/dev/null", str(path)]
    shown = [entry for key in ("PATH", "PYTHONPATH") for entry in env.get(key, "").split(os.pathsep)]
    for entry in dict.fromkeys(shown):
        if _hidden_by_cell(entry, home) and Path(entry).is_dir():
            line += ["--ro-bind", entry, entry]
    for grant in ordered:
        line += [part for bind in GRANTS[grant] for part in bind]
    for path in writable:
        line += ["--bind", str(path), str(path)]
    return [*line, "--", *argv]

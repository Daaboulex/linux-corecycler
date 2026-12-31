#!/usr/bin/env python3
"""The import graph of src/corecycler, the reach of each module, and the scope of a change.

Each module sits in one ring of the table in pyproject.toml ([tool.corecycler.rings]): logic,
host, readers, shell, from the inside out. A module is in the ring of the longest table entry it
equals or sits under; the package itself is logic, so a new module is pure until the table puts
it elsewhere. A module imports only its own ring and the ones inside it, reaches the machine
(processes, signals, files it locks, the database, sockets, the bus) only from host, and names a
system path only from host. [tool.corecycler.rings.allowed] lists what today breaks those rules,
module by module; an entry that is no longer true is itself a problem, so the list only shrinks,
and so is a ring entry that names no module. An import counts in either form, of a module or of a
name from it, and so does a package naming one of its own modules in a string, as a loader does.
A test file reaches what it imports and what every module of tests/ it imports imports, but not
what conftest imports: conftest is loaded for every test, so its imports would put every test in
the scope of anything it reaches.

    python3 scripts/scope.py src/corecycler/smu/driver.py
"""

from __future__ import annotations

import argparse
import ast
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RINGS = ("logic", "host", "readers", "shell")
EFFECTS = (
    "subprocess",
    "sqlite3",
    "fcntl",
    "ctypes",
    "socket",
    "PySide6.QtDBus",
    "os.kill",
    "os.killpg",
    "shutil.rmtree",
)
SYSTEM_ROOTS = ("/sys", "/proc", "/dev", "/run", "/etc")


@dataclass
class Module:
    name: str
    path: Path
    imports: set[str] = field(default_factory=set)
    effects: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    imported_from: list[tuple[str, list[str]]] = field(default_factory=list)


def module_name(path: Path, src: Path) -> str:
    return ".".join(path.relative_to(src).with_suffix("").parts).removesuffix(".__init__")


def _effect(name: str) -> str | None:
    return next((effect for effect in EFFECTS if name == effect or name.startswith(f"{effect}.")), None)


def _system(value: str) -> bool:
    return any(value == root or value.startswith(f"{root}/") for root in SYSTEM_ROOTS)


def _absolute(node: ast.ImportFrom, module: str, is_package: bool) -> str:
    parts = module.split(".")[: None if is_package else -1]
    base = parts[: len(parts) - node.level + 1] if node.level else []
    return ".".join(filter(None, (*base, node.module)))


def _called(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        return [f"{node.func.value.id}.{node.func.attr}"]
    return []


def read(package: Path) -> dict[str, Module]:
    found: dict[str, Module] = {}
    strings: dict[str, set[str]] = {}
    for path in sorted(package.rglob("*.py")):
        module = Module(module_name(path, package.parent), path)
        is_package = path.name == "__init__.py"
        for node in ast.walk(ast.parse(path.read_text())):
            names = _called(node)
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
                module.imports.update(names)
            if isinstance(node, ast.ImportFrom):
                target = _absolute(node, module.name, is_package)
                names = [target, *(f"{target}.{alias.name}" for alias in node.names)]
                module.imported_from.append((target, [alias.name for alias in node.names]))
            module.effects.update(filter(None, map(_effect, names)))
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _system(node.value):
                    module.paths.add(node.value)
                strings.setdefault(module.name, set()).add(node.value)
        found[module.name] = module
    for module in found.values():
        for target, names in module.imported_from:
            module.imports.update(f"{target}.{name}" if f"{target}.{name}" in found else target for name in names)
        module.imports.update(f"{module.name}.{text}" for text in strings.get(module.name, ()))
        module.imports = {name for name in module.imports if name in found} - {module.name}
    return found


def ring_of(name: str, rings: dict[str, list[str]]) -> str:
    entries = [(entry, ring) for ring in RINGS for entry in rings.get(ring, [])]
    held = [(entry, ring) for entry, ring in entries if name == entry or name.startswith(f"{entry}.")]
    return max(held, key=lambda pair: len(pair[0]))[1] if held else RINGS[0]


def table(pyproject: Path) -> dict:
    return tomllib.loads(pyproject.read_text())["tool"]["corecycler"]["rings"]


def problems(modules: dict[str, Module], rings: dict) -> list[str]:
    allowed = rings.get("allowed", {})
    found = []
    seen: dict[str, set[str]] = {}
    for module in modules.values():
        ring = ring_of(module.name, rings)
        reach = {
            *(f"imports {name}" for name in module.imports if RINGS.index(ring_of(name, rings)) > RINGS.index(ring)),
            *(f"uses {effect}" for effect in module.effects if ring != "host"),
            *(f"names {path}" for path in module.paths if ring != "host"),
        }
        seen[module.name] = reach
        found += [f"{module.name} ({ring}) {item}" for item in sorted(reach - set(allowed.get(module.name, [])))]
    for name, items in sorted(allowed.items()):
        found += [
            f"{name}: the allowed entry '{item}' is no longer true"
            for item in items
            if item not in seen.get(name, set())
        ]
    found += [
        f"the {ring} entry {entry} names no module"
        for ring in RINGS
        for entry in rings.get(ring, [])
        if not any(name == entry or name.startswith(f"{entry}.") for name in modules)
    ]
    return found


def reaching(modules: dict[str, Module], name: str) -> set[str]:
    found, todo = set(), [name]
    while todo:
        current = todo.pop()
        for other in modules.values():
            if current in other.imports and other.name not in found:
                found.add(other.name)
                todo.append(other.name)
    return found - {name}


def _imported(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            base = [node.module] if node.module else []
            found.update(base)
            found.update(".".join([*base, alias.name]) for alias in node.names)
    return found


def test_imports(path: Path) -> set[str]:
    helpers = {item.stem: item for item in path.parent.glob("*.py") if item.stem != "conftest"}
    found, todo, opened = set(), [path], set()
    while todo:
        current = todo.pop()
        if current in opened:
            continue
        opened.add(current)
        names = _imported(current)
        found |= names
        for name in names:
            stem = name.removeprefix("tests.").split(".")[0]
            if stem in helpers:
                todo.append(helpers[stem])
    return found


def tests_of(names: set[str], tests: Path) -> list[str]:
    return [f"tests/{path.name}" for path in sorted(tests.glob("test_*.py")) if test_imports(path) & names]


def scope(files: list[Path], root: Path) -> str:
    src = root / "src"
    modules = read(src / "corecycler")
    rings = table(root / "pyproject.toml")
    lines = []
    for path in files:
        if not path.resolve().is_relative_to(src / "corecycler"):
            continue
        name = module_name(path.resolve(), src)
        module = modules[name]
        users = reaching(modules, name)
        lines.append(f"{name}: {ring_of(name, rings)}")
        lines.append(f"  reaches: {', '.join(sorted(module.effects | module.paths)) or 'nothing outside'}")
        lines.append(f"  imported by: {', '.join(sorted(users)) or 'nothing'}")
        lines.append(f"  tests: {', '.join(tests_of({name, *users}, root / 'tests')) or 'none'}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+", type=Path)
    print(scope(parser.parse_args().files, REPO))


if __name__ == "__main__":
    main()

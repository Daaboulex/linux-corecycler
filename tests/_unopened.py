"""The ways a history database on disk cannot be opened, each as it happens to the file, never as a raised error."""

from __future__ import annotations

import contextlib
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@contextlib.contextmanager
def held_by_another_program(folder: Path) -> Iterator[Path]:
    path = folder / "history.db"
    with contextlib.closing(sqlite3.connect(path, autocommit=True)) as other:
        other.execute("BEGIN IMMEDIATE")
        yield path


@contextlib.contextmanager
def behind_a_damaged_page(folder: Path) -> Iterator[Path]:
    path = folder / "history.db"
    with contextlib.closing(sqlite3.connect(path)) as raw:
        raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        root = raw.execute("SELECT rootpage FROM sqlite_master WHERE name='tuner_events'").fetchone()[0]
        size = raw.execute("PRAGMA page_size").fetchone()[0]
    image = bytearray(path.read_bytes())
    image[(root - 1) * size : (root - 1) * size + 64] = b"\xff" * 64
    path.write_bytes(image)
    yield path


@contextlib.contextmanager
def under_a_newer_schema(folder: Path) -> Iterator[Path]:
    path = folder / "history.db"
    with contextlib.closing(sqlite3.connect(path, autocommit=True)) as raw:
        raw.execute("UPDATE schema_version SET version=version+1000")
    yield path


@contextlib.contextmanager
def no_database(folder: Path) -> Iterator[Path]:
    path = folder / "text.db"
    path.write_text("not a database, only some text that is long enough to be read as a header")
    yield path


@contextlib.contextmanager
def under_a_file_where_its_folder_goes(folder: Path) -> Iterator[Path]:
    (folder / "taken").write_text("")
    yield folder / "taken" / "history.db"


CANNOT_BE_OPENED = {
    "another program holds it": held_by_another_program,
    "a damaged page": behind_a_damaged_page,
    "a newer schema": under_a_newer_schema,
    "no database": no_database,
    "a file where its folder goes": under_a_file_where_its_folder_goes,
}

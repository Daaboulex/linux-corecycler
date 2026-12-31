"""Tests for history.export — JSON and CSV export."""

from __future__ import annotations

import csv
import io
import json

import pytest

from corecycler.config import paths
from corecycler.history.db import (
    CoreResultRecord,
    EventRecord,
    HistoryDB,
    RunRecord,
    TelemetrySample,
    TuningContextRecord,
)
from corecycler.history.export import (
    export_run_csv,
    export_run_csv_file,
    export_run_json,
    export_run_json_file,
    export_runs_bulk_csv,
    export_runs_bulk_csv_file,
)


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture
def populated_db(db):
    """DB with one completed run, 2 cores, events, and telemetry."""
    run = RunRecord(
        cpu_model="AMD Ryzen 9 9950X3D",
        physical_cores=16,
        backend="mprime",
        stress_mode="SSE",
        fft_preset="SMALL",
        seconds_per_core=600,
    )
    run_id = db.create_run(run)

    for cid in [0, 1]:
        db.insert_core_result(
            CoreResultRecord(
                run_id=run_id,
                core_id=cid,
                ccd=0,
                cycle=0,
                passed=cid == 0,
                elapsed_seconds=600.0 if cid == 0 else 120.0,
                error_message=None if cid == 0 else "MCE detected",
                error_type=None if cid == 0 else "mce",
                peak_freq_mhz=5800.0,
                max_temp_c=82.0,
                min_vcore_v=1.05,
                max_vcore_v=1.35,
            )
        )

    db.insert_event(EventRecord(run_id=run_id, event_type="core_start", core_id=0, message="Core 0 started"))
    db.insert_event(EventRecord(run_id=run_id, event_type="error", core_id=1, message="MCE detected"))

    db.insert_telemetry_block(
        [
            TelemetrySample(
                run_id=run_id, core_id=0, timestamp="2026-10-07T10:00:00+00:00", freq_mhz=5500, temp_c=75.0, vcore_v=1.2
            ),
            TelemetrySample(
                run_id=run_id,
                core_id=0,
                timestamp="2026-10-07T10:00:00+00:00",
                freq_mhz=5600,
                temp_c=76.0,
                vcore_v=1.21,
            ),
        ]
    )

    db.finish_run(run_id, status="completed", total_cores=2, cores_passed=1, cores_failed=1, total_seconds=720.0)

    return db, run_id


class TestJsonExport:
    def test_basic_structure(self, populated_db):
        db, run_id = populated_db
        text = export_run_json(db, run_id)
        data = json.loads(text)

        assert "run" in data
        assert "core_results" in data
        assert "events" in data
        assert data["run"]["cpu_model"] == "AMD Ryzen 9 9950X3D"
        assert len(data["core_results"]) == 2
        assert len(data["events"]) == 2

    def test_without_events(self, populated_db):
        db, run_id = populated_db
        text = export_run_json(db, run_id, include_events=False)
        data = json.loads(text)
        assert "events" not in data

    def test_with_telemetry(self, populated_db):
        db, run_id = populated_db
        text = export_run_json(db, run_id, include_telemetry=True)
        data = json.loads(text)
        assert "telemetry" in data
        assert len(data["telemetry"]) == 2

    def test_without_telemetry(self, populated_db):
        db, run_id = populated_db
        text = export_run_json(db, run_id, include_telemetry=False)
        data = json.loads(text)
        assert "telemetry" not in data

    def test_nonexistent_run(self, db):
        with pytest.raises(ValueError, match="not found"):
            export_run_json(db, 9999)


class TestCsvExport:
    def test_basic_structure(self, populated_db):
        db, run_id = populated_db
        text = export_run_csv(db, run_id)
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)

        assert len(rows) == 2
        assert rows[0]["core_id"] == "0"
        assert rows[0]["passed"] == "True"
        assert rows[1]["core_id"] == "1"
        assert rows[1]["passed"] == "False"
        assert rows[1]["error_type"] == "mce"
        assert rows[0]["cpu_model"] == "AMD Ryzen 9 9950X3D"

    def test_nonexistent_run(self, db):
        with pytest.raises(ValueError, match="not found"):
            export_run_csv(db, 9999)


class TestBulkCsvExport:
    def test_multiple_runs(self, db):
        r1 = db.create_run(RunRecord(cpu_model="CPU1", backend="mprime"))
        r2 = db.create_run(RunRecord(cpu_model="CPU2", backend="stress-ng"))

        db.insert_core_result(CoreResultRecord(run_id=r1, core_id=0, passed=True, elapsed_seconds=600))
        db.insert_core_result(CoreResultRecord(run_id=r2, core_id=0, passed=False, elapsed_seconds=120))

        text = export_runs_bulk_csv(db, [r1, r2])
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)

        assert len(rows) == 2
        assert rows[0]["backend"] == "mprime"
        assert rows[1]["backend"] == "stress-ng"

    def test_empty_list(self, db):
        text = export_runs_bulk_csv(db, [])
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)
        assert len(rows) == 0

    def test_nonexistent_run_skipped(self, db):
        r1 = db.create_run(RunRecord(cpu_model="exists"))
        db.insert_core_result(CoreResultRecord(run_id=r1, core_id=0))

        text = export_runs_bulk_csv(db, [r1, 9999])
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)
        assert len(rows) == 1


class TestExportFiles:
    @pytest.mark.req("HIST.export")
    @pytest.mark.parametrize("write", [export_run_json_file, export_run_csv_file, export_runs_bulk_csv_file])
    def test_an_export_that_fails_half_way_leaves_the_file_that_was_there(
        self, populated_db, tmp_path, monkeypatch, write
    ):
        db, run_id = populated_db
        out = tmp_path / "new folder" / "run"
        runs = [run_id] if write is export_runs_bulk_csv_file else run_id
        write(db, runs, out)
        whole = out.read_text()
        assert "AMD Ryzen 9 9950X3D" in whole

        def full(_handle):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(paths.os, "fsync", full)
        with pytest.raises(OSError, match="No space left on device"):
            write(db, runs, out)
        assert out.read_text() == whole
        assert [entry.name for entry in out.parent.iterdir()] == ["run"]


class TestJsonExportWithContext:
    def test_includes_tuning_context(self, db):
        """A run linked to a tuning context embeds that context in the JSON export."""
        ctx_id = db.create_context(
            TuningContextRecord(
                bios_version="1.0.0.0",
                co_offsets_json='{"0": -30, "1": -25}',
                co_hash="ctx-hash-abc",
                ppt_limit_w=225.0,
            )
        )
        run_id = db.create_run(RunRecord(cpu_model="AMD Ryzen 9 9950X3D", backend="mprime", context_id=ctx_id))
        db.insert_core_result(CoreResultRecord(run_id=run_id, core_id=0, passed=True))

        data = json.loads(export_run_json(db, run_id))

        assert "tuning_context" in data
        assert data["tuning_context"]["co_hash"] == "ctx-hash-abc"
        assert data["tuning_context"]["ppt_limit_w"] == 225.0

from __future__ import annotations

import csv
import hashlib
import json
import threading
import warnings
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from heatstressbench.app import parquet as parquet_module
from heatstressbench.app import provenance
from heatstressbench.app.analysis.results import COMPARISON_RESULT_SCHEMA_ID, RESULT_HEADER
from heatstressbench.app.contracts import (
    COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
    COMPARISON_PARQUET_FLOAT64_SCHEMA_ID,
)
from heatstressbench.app.data.era5.sharded import (
    SCHEMA_ID,
    execution_shards,
    sharded_bundle_id,
    verify_sharded_era5_dataset,
)
from heatstressbench.app.data.sharded import prepare_dataset
from heatstressbench.app.parquet import (
    DIAGNOSTIC_HEADER,
    PYARROW_VERSION,
    convert_adapter_result,
    verify_parquet_result,
)
from heatstressbench.app.parquet import validation as parquet_validation
from heatstressbench.app.run import engine as runs
from heatstressbench.app.run import state as run_state
from heatstressbench.app.run.engine import execution as run_execution
from heatstressbench.app.run.engine import recovery as run_recovery
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.app.wind import CONFIGURABLE_WIND_TERRAIN_TARGETS
from heatstressbench.errors import BundleError, RunError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, read_object, sha256_file

netCDF4 = pytest.importorskip("netCDF4")
np = pytest.importorskip("numpy")
pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

SOURCE_IDENTITY = {
    "version": "1.0.0.dev0",
    "git_commit": "a" * 40,
    "source_state": "clean",
    "source": "environment",
}
PLATFORM = {"os": "linux", "architecture": "amd64", "variant": None}


def _expanded_results(content: str) -> bytes:
    lines = content.splitlines()
    assert lines and lines[0] == "cycle_ordinal,row_id,row_ordinal,status,value_c"
    expanded = [",".join(RESULT_HEADER)]
    for line in lines[1:]:
        fields = line.split(",")
        assert len(fields) == 5
        expanded.append(",".join((*fields, fields[3], fields[4], fields[3], fields[4])))
    return ("\n".join(expanded) + "\n").encode("ascii")


def _images() -> dict[str, dict[str, object]]:
    return {
        target: {
            "reference": f"hsb/{target}:test",
            "resolved_id": f"sha256:{index:064x}",
            "platform": dict(PLATFORM),
        }
        for index, target in enumerate(TARGETS, 1)
    }


@pytest.fixture(autouse=True)
def _stable_environment(monkeypatch) -> None:
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))

    def inspect(reference: str) -> dict[str, object]:
        return {"reference": reference, "resolved_id": reference, "platform": dict(PLATFORM)}

    monkeypatch.setattr(run_recovery, "inspect_image", inspect)


def _coordinates(dataset: netCDF4.Dataset) -> None:
    dataset.createDimension("latitude", 2)
    dataset.createDimension("longitude", 2)
    latitude = dataset.createVariable("latitude", "f8", ("latitude",))
    longitude = dataset.createVariable("longitude", "f8", ("longitude",))
    latitude[:] = [0.25, 0.0]
    longitude[:] = [0.0, 0.25]


def _write_mask(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with netCDF4.Dataset(path, "w") as dataset:
        _coordinates(dataset)
        mask = dataset.createVariable("lsm", "f4", ("latitude", "longitude"))
        mask.units = "1"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            mask[:] = np.asarray([[1.0, 0.75], [0.6, 1.0]], dtype=np.float32)


def _write_day(path: Path, day: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with netCDF4.Dataset(path, "w") as dataset:
        _coordinates(dataset)
        dataset.createDimension("valid_time", 24)
        time = dataset.createVariable("valid_time", "i8", ("valid_time",))
        time.units = "seconds since 1970-01-01 00:00:00"
        time.calendar = "standard"
        values = [datetime(day.year, day.month, day.day, hour, tzinfo=UTC) for hour in range(24)]
        time[:] = netCDF4.date2num(values, units=time.units, calendar=time.calendar)
        specifications = {
            "t2m": ("K", 303.15),
            "d2m": ("K", 298.15),
            "u10": ("m s-1", 1.0),
            "v10": ("m s-1", 1.0),
            "sp": ("Pa", 100_000.0),
            "ssrd": ("J m-2", 1_080_000.0),
            "fdir": ("J m-2", 360_000.0),
        }
        for name, (units, value) in specifications.items():
            variable = dataset.createVariable(
                name,
                "f4",
                ("valid_time", "latitude", "longitude"),
                chunksizes=(24, 1, 2),
            )
            variable.units = units
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                variable[:] = np.full((24, 2, 2), value, dtype=np.float32)


def _dataset(root: Path, days: tuple[date, ...] = (date(2025, 1, 1),)) -> Path:
    root.mkdir()
    mask = root / "land-mask.nc"
    _write_mask(mask)
    records = []
    for day in days:
        path = root / "days" / f"{day.isoformat()}.nc"
        _write_day(path, day)
        records.append(
            {
                "date": day.isoformat(),
                "path": path.relative_to(root).as_posix(),
                "role": "day",
                "sha256": sha256_file(path),
            }
        )
    manifest = {
        "bundle_id": sharded_bundle_id(
            sha256_file(mask),
            tuple((str(record["date"]), str(record["sha256"])) for record in records),
        ),
        "classification": "model-derived",
        "days": records,
        "format_version": 2,
        "land_mask": {
            "path": "land-mask.nc",
            "role": "land-mask",
            "sha256": sha256_file(mask),
        },
        "schema_id": SCHEMA_ID,
    }
    (root / "manifest.json").write_bytes(canonical_json(manifest))
    return root


def _mount(command: list[str], destination: str) -> Path:
    value = next(item for item in command if f",dst={destination}" in item)
    return Path(value.split(",src=", 1)[1].split(",dst=", 1)[0])


def _fake_process(
    fail_once: set[str] | None = None,
    calls: list[str] | None = None,
    workloads: list[tuple[str, Path]] | None = None,
):
    failures = fail_once if fail_once is not None else set()
    lock = threading.Lock()

    def execute(command: list[str], timeout: int, name: str, **kwargs: object) -> Measurement:
        del timeout
        target = next(
            item
            for item in sorted(TARGETS, key=len, reverse=True)
            if name.startswith(f"hsb-run-{item}-")
        )
        with lock:
            if calls is not None:
                calls.append(target)
            should_fail = target in failures
            if should_fail:
                failures.remove(target)
        if should_fail:
            return Measurement(1, 1, False, 0)
        output = _mount(command, "/output")
        workload = _mount(command, "/input/workload.csv")
        if workloads is not None:
            with lock:
                workloads.append((target, workload))
        configuration = _mount(command, "/input/run-config.json")
        assert workload.parent.stat().st_mode & 0o777 == 0o777
        assert workload.stat().st_mode & 0o777 == 0o444
        assert output.stat().st_mode & 0o777 == 0o777
        output.mkdir(parents=True, exist_ok=True)
        cycles = int(command[-2])
        with workload.open(encoding="ascii", newline="") as stream:
            row_ids = [row["row_id"] for row in csv.DictReader(stream)]
        content = [",".join(RESULT_HEADER) + "\n"]
        for cycle in range(1, cycles + 1):
            content.extend(
                f"{cycle},{row_id},{ordinal},ok,30.5,ok,32,ok,25\n"
                for ordinal, row_id in enumerate(row_ids, 1)
            )
        results = "".join(content).encode("ascii")
        (output / "results.csv").write_bytes(results)
        image_id = next(
            item.removeprefix("HSB_IMAGE_ID=")
            for item in command
            if item.startswith("HSB_IMAGE_ID=")
        )
        manifest = {
            "cycles": cycles,
            "format_version": 3,
            "image_id": image_id,
            "result_rows": len(row_ids) * cycles,
            "results_sha256": hashlib.sha256(results).hexdigest(),
            "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
            "run_configuration_sha256": sha256_file(configuration),
            "target_id": target,
        }
        diagnostics_enabled = target == "heatstress-jl" and "HSB_DIAGNOSTICS=1" in command
        if diagnostics_enabled:
            diagnostic_content = [",".join(DIAGNOSTIC_HEADER) + "\n"]
            for cycle in range(1, cycles + 1):
                diagnostic_content.extend(
                    f"{cycle},{row_id},{ordinal},ok,false,converged,converged,32,25,"
                    "30.5,1,10,2,1.5,1.5,neutral,0.2,false,true,false\n"
                    for ordinal, row_id in enumerate(row_ids, 1)
                )
            diagnostics = "".join(diagnostic_content).encode("ascii")
            (output / "diagnostics.csv").write_bytes(diagnostics)
            manifest.update(
                {
                    "diagnostics_rows": len(row_ids) * cycles,
                    "diagnostics_sha256": hashlib.sha256(diagnostics).hexdigest(),
                }
            )
        (output / "adapter-report.json").write_bytes(canonical_json(manifest))
        return Measurement(1, 0, False, 0)

    return execute


def test_dataset_verification_and_overridden_shards(tmp_path: Path) -> None:
    root = _dataset(tmp_path / "dataset", (date(2025, 1, 1), date(2025, 1, 2)))
    dataset = verify_sharded_era5_dataset(root)
    assert len(dataset.land_cells) == 4
    assert [shard.candidate_rows for shard in execution_shards(dataset, 48)] == [48] * 4
    assert len(execution_shards(dataset, 1_000_000)) == 2
    with pytest.raises(BundleError, match="at least 24"):
        execution_shards(dataset, 23)

    day = root / "days" / "2025-01-02.nc"
    day.write_bytes(day.read_bytes() + b"tamper")
    with pytest.raises(BundleError, match="artifact differs"):
        verify_sharded_era5_dataset(root)


def test_sharded_run_writes_parquet_and_preserves_v1_dispatch(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    workloads: list[tuple[str, Path]] = []
    monkeypatch.setattr(
        run_execution,
        "run_process",
        _fake_process(calls=calls, workloads=workloads),
    )
    output = tmp_path / "run"
    result = runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    assert result["status"] == "succeeded"
    assert calls == list(TARGETS) * 2
    for offset in range(0, len(workloads), len(TARGETS)):
        shard_workloads = dict(workloads[offset : offset + len(TARGETS)])
        assert len(set(shard_workloads.values())) == 4
        assert (
            shard_workloads["heatstress-r"]
            == shard_workloads["argonne-liljegren-c"]
            == shard_workloads["thermofeel"]
        )
    parquet_path = output / "results" / "2025-01-01" / "0001" / TARGETS[0]
    verified = verify_parquet_result(parquet_path)
    assert verified["result_rows"] == 48
    assert verified["pyarrow_version"] == PYARROW_VERSION
    assert result["execution"]["parquet"] == {
        "float_encoding": "byte_stream_split",
        "float_type": "float32",
    }
    assert result["execution"]["result_schema_id"] == COMPARISON_PARQUET_FLOAT32_SCHEMA_ID
    schema = pq.ParquetFile(parquet_path / "results.parquet").schema_arrow
    assert schema == pa.schema(
        [
            pa.field("cycle_ordinal", pa.uint32(), nullable=False),
            pa.field("row_id", pa.string(), nullable=False),
            pa.field("row_ordinal", pa.uint32(), nullable=False),
            pa.field("wbgt_status", pa.string(), nullable=False),
            pa.field("wbgt_c", pa.float32(), nullable=True),
            pa.field("tg_status", pa.string(), nullable=False),
            pa.field("tg_c", pa.float32(), nullable=True),
            pa.field("tnwb_status", pa.string(), nullable=False),
            pa.field("tnwb_c", pa.float32(), nullable=True),
        ]
    )
    assert not (output / "workloads").exists()
    assert not (output / "maps").exists()
    state = run_state.unit(output, "2025-01-01-0001::thermofeel")
    assert state is not None
    assert "materialization_sha256" in state["projection"]
    assert "canonical_sha256" not in state["projection"]
    assert {artifact["path"] for artifact in state["result"]["artifacts"]} == {
        "result-manifest.json",
        "results.parquet",
    }
    assert all(
        len(artifact["sha256"]) == 64 and artifact["size_bytes"] > 0
        for artifact in state["result"]["artifacts"]
    )
    calls.clear()
    assert runs.resume(output)["status"] == "succeeded"
    assert calls == []

    calls.clear()
    default_output = tmp_path / "run-default"
    default_result = runs.start(
        prepare_dataset(dataset),
        default_output,
        _images(),
        cycles=1,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    assert default_result["execution"]["maximum_rows_per_shard"] == 1_055_544
    assert default_result["execution"]["timeout_seconds"] == 240
    assert default_result["execution"]["diagnostics"] is False
    assert default_result["scheduler"] == {
        "maximum_materializers": 1,
        "maximum_workers": 1,
        "mode": "shard-affine",
        "timings": "operational-only",
    }
    assert calls == list(TARGETS)

    with pytest.raises(RunError, match="at least 24"):
        runs.start(
            prepare_dataset(dataset),
            tmp_path / "run-invalid",
            _images(),
            cycles=1,
            timeout=5,
            maximum_rows_per_shard=23,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    with pytest.raises(RunError, match="maximum workers must be positive"):
        runs.start(
            prepare_dataset(dataset),
            tmp_path / "run-invalid-workers",
            _images(),
            cycles=1,
            timeout=5,
            maximum_workers=0,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    with pytest.raises(RunError, match="maximum materializers must be positive"):
        runs.start(
            prepare_dataset(dataset),
            tmp_path / "run-invalid-materializers",
            _images(),
            cycles=1,
            timeout=5,
            maximum_materializers=0,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )


def test_sharded_run_records_and_applies_parquet_overrides(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"

    result = runs.start(
        prepare_dataset(_dataset(tmp_path / "dataset")),
        output,
        {TARGETS[0]: _images()[TARGETS[0]]},
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        target_order=(TARGETS[0],),
        parquet={"float_encoding": "plain", "float_type": "float64"},
        wind_terrains=dict.fromkeys(
            CONFIGURABLE_WIND_TERRAIN_TARGETS.intersection((TARGETS[0],)), "urban"
        ),
    )

    assert result["execution"]["parquet"] == {
        "float_encoding": "plain",
        "float_type": "float64",
    }
    assert result["execution"]["result_schema_id"] == COMPARISON_PARQUET_FLOAT64_SCHEMA_ID
    target = output / "results" / "2025-01-01" / "0001" / TARGETS[0]
    parquet = pq.ParquetFile(target / "results.parquet")
    assert parquet.schema_arrow.field("wbgt_c").type == pa.float64()
    assert "BYTE_STREAM_SPLIT" not in parquet.metadata.row_group(0).column(4).encodings
    assert verify_parquet_result(target, float_type="float64", float_encoding="plain")[
        "parquet"
    ] == {"float_encoding": "plain", "float_type": "float64"}


def test_sharded_run_can_select_targets(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    workloads: list[tuple[str, Path]] = []
    monkeypatch.setattr(
        run_execution,
        "run_process",
        _fake_process(calls=calls, workloads=workloads),
    )
    output = tmp_path / "run"
    selected = tuple(target for target in TARGETS if target != "heatstress")

    result = runs.start(
        prepare_dataset(dataset),
        output,
        {target: image for target, image in _images().items() if target in selected},
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        target_order=selected,
        wind_terrains=dict.fromkeys(
            CONFIGURABLE_WIND_TERRAIN_TARGETS.intersection(selected), "urban"
        ),
    )

    assert result["execution"]["target_order"] == list(selected)
    assert set(result["targets"]) == set(selected)
    assert calls == list(selected) * 2
    assert {path.name for _target, path in workloads} == {
        "julia.csv",
        "base.csv",
        "kwodzicki-pywbgt.csv",
    }
    timing_events = [
        json.loads(line) for line in (output / "operational-timings.jsonl").read_text().splitlines()
    ]
    phases = {event["phase"] for event in timing_events}
    assert {
        "state_checkpoint_write",
        "unit_checkpoint_write",
        "csv_validation",
        "hashing",
        "materialization_queue_wait",
        "parquet_encoding",
        "projection_assembly",
        "execution_queue_wait",
        "shard_execution",
        "container_execution",
        "scheduler_summary",
        "source_read",
    } <= phases
    assert all(
        isinstance(event["duration_ns"], int) and event["duration_ns"] >= 0
        for event in timing_events
    )
    container_events = [event for event in timing_events if event["phase"] == "container_execution"]
    assert len(container_events) == len(selected) * 2
    assert {event["target_id"] for event in container_events} == set(selected)
    assert all(isinstance(event["shard_id"], str) for event in container_events)
    summary = [event for event in timing_events if event["phase"] == "scheduler_summary"]
    assert len(summary) == 1
    assert summary[0]["maximum_materializers_configured"] == 1
    assert summary[0]["maximum_workers_configured"] == 1
    assert summary[0]["max_materializing"] <= 1
    assert summary[0]["max_executing"] <= 1
    assert not (output / "state" / "2025-01-01" / "0001" / f"{TARGETS[0]}.json").exists()
    assert runs.verify(output)["status"] == "succeeded"
    assert runs.resume(output)["status"] == "succeeded"


def test_sharded_run_can_enable_heatstress_jl_diagnostics(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"

    result = runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        diagnostics=True,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert result["execution"]["diagnostics"] is True
    heatstress_jl = output / "results" / "2025-01-01" / "0001" / "heatstress-jl"
    assert verify_parquet_result(heatstress_jl)["diagnostics"] is not None
    assert (heatstress_jl / "diagnostics.parquet").is_file()


def test_run_date_range_limits_shards_and_is_reapplied(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(
        tmp_path / "dataset",
        (date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)),
    )
    calls: list[str] = []
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls=calls))
    output = tmp_path / "run"

    result = runs.start(
        prepare_dataset(dataset, start=date(2025, 1, 2), end=date(2025, 1, 2)),
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert result["execution"]["date_range"] == {
        "end": "2025-01-02",
        "start": "2025-01-02",
    }
    assert result["dataset"]["verification"] == {  # type: ignore[index]
        "method": "adapter-schema-and-content-v1",
        "scope": {
            "date_from": "2025-01-02",
            "date_to": "2025-01-02",
            "kind": "selected",
        },
    }
    assert calls == list(TARGETS) * 2
    assert {path.name for path in (output / "results").iterdir()} == {"2025-01-02"}
    assert runs.verify(output, workers=2)["status"] == "succeeded"
    assert runs.resume(output)["status"] == "succeeded"

    with pytest.raises(RunError, match="date range is invalid"):
        prepare_dataset(
            dataset,
            start=date(2025, 1, 2),
        )
    with pytest.raises(BundleError, match="unavailable or incomplete"):
        prepare_dataset(
            dataset,
            start=date(2025, 1, 3),
            end=date(2025, 1, 4),
        )


def test_failed_unit_is_resumed_without_reexecuting_successes(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(run_execution, "run_process", _fake_process(failures, calls))
    output = tmp_path / "run"
    with pytest.raises(RunError, match="failed execution units"):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            maximum_rows_per_shard=48,
            maximum_workers=2,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    assert sorted(calls) == sorted(TARGETS * 2)
    assert runs.verify(output)["status"] == "failed"
    failed_key = next(
        key for key, value in run_state.iter_units(output) if value["status"] == "failed"
    )
    failed_shard = failed_key.split("::", 1)[0]
    original_materialize = run_execution.materialize_shard
    materialized: list[str] = []

    def track_materialization(
        root,
        adapter,
        verified,
        shard,
        targets,
        wind_heights=None,
        wind_terrains=None,
        urban_mask=None,
    ):
        materialized.append(adapter.shard_id(shard))
        return original_materialize(
            root, adapter, verified, shard, targets, wind_heights, wind_terrains, urban_mask
        )

    monkeypatch.setattr(run_execution, "materialize_shard", track_materialization)
    calls.clear()
    assert runs.resume(output)["status"] == "succeeded"
    assert calls == ["heatstress-jl"]
    assert materialized == [failed_shard]


def test_serial_and_concurrent_durable_results_are_identical(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset", (date(2025, 1, 1), date(2025, 1, 2)))
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    serial = tmp_path / "serial"
    concurrent = tmp_path / "concurrent"

    runs.start(
        prepare_dataset(dataset),
        serial,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        maximum_workers=1,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    runs.start(
        prepare_dataset(dataset),
        concurrent,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        maximum_materializers=2,
        maximum_workers=3,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    def inventory(root: Path) -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): sha256_file(path)
            for path in sorted((root / "results").rglob("*"))
            if path.is_file()
        }

    assert inventory(serial) == inventory(concurrent)


def test_resume_adopts_result_promoted_before_state_checkpoint(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls=calls))
    output = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=1_000_000,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    key = "2025-01-01-0001::thermofeel"
    state = run_state.unit(output, key)
    assert state is not None
    state.update({"failure": None, "result": None, "status": "running"})
    state["attempts"][-1]["completed_at_utc"] = None
    run_state.write_unit(output, key, state)

    def fail_execution(root_state: dict[str, object]) -> None:
        execution = root_state["execution"]
        assert isinstance(execution, dict)
        execution["status"] = "failed"
        root_state["phase"] = "failed"

    run_state.update_run_state(output, fail_execution)
    calls.clear()
    assert runs.resume(output)["status"] == "succeeded"
    assert calls == []


def test_run_verification_rejects_corrupted_parquet(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=1_000_000,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    result = output / "results" / "2025-01-01" / "0001" / "thermofeel" / "results.parquet"
    result.write_bytes(result.read_bytes() + b"tamper")
    with pytest.raises(RunError, match="identity"):
        runs.verify(output)


def test_parquet_conversion_is_deterministic_and_rejects_bad_values(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    workload.write_text(
        "row_id,air_temperature_c\nera5-global-cell-2025010100,30\n", encoding="ascii"
    )
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    results = _expanded_results(
        "cycle_ordinal,row_id,row_ordinal,status,value_c\n1,era5-global-cell-2025010100,1,ok,30.5\n"
    )
    (adapter / "results.csv").write_bytes(results)
    adapter_manifest = {
        "cycles": 1,
        "format_version": 3,
        "image_id": "sha256:" + "a" * 64,
        "result_rows": 1,
        "results_sha256": hashlib.sha256(results).hexdigest(),
        "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
        "run_configuration_sha256": "b" * 64,
        "target_id": "thermofeel",
    }
    (adapter / "result-manifest.json").write_bytes(canonical_json(adapter_manifest))
    digests = []
    for ordinal in (1, 2):
        destination = tmp_path / f"converted-{ordinal}"
        convert_adapter_result(
            adapter,
            destination,
            workload,
            target="thermofeel",
            cycles=1,
            configuration_sha256="b" * 64,
            image_id="sha256:" + "a" * 64,
            workload_sha256=sha256_file(workload),
        )
        digests.append(sha256_file(destination / "results.parquet"))
    assert len(set(digests)) == 1
    destination = tmp_path / "converted-1"
    assert verify_parquet_result(destination, workload=workload, cycles=1)["result_rows"] == 1
    changed_workload = tmp_path / "changed-workload.csv"
    changed_workload.write_text(
        "row_id,air_temperature_c\nera5-global-cell-2025010101,30\n", encoding="ascii"
    )
    with pytest.raises(RunError, match="identities differ"):
        verify_parquet_result(destination, workload=changed_workload, cycles=1)
    with pytest.raises(RunError, match="coverage inputs are incomplete"):
        verify_parquet_result(destination, workload=workload)

    bad = results.replace(b"30.5", b"nan", 1)
    (adapter / "results.csv").write_bytes(bad)
    adapter_manifest["results_sha256"] = hashlib.sha256(bad).hexdigest()
    (adapter / "result-manifest.json").write_bytes(canonical_json(adapter_manifest))
    with pytest.raises(RunError, match="non-finite"):
        convert_adapter_result(
            adapter,
            tmp_path / "bad",
            workload,
            target="thermofeel",
            cycles=1,
            configuration_sha256="b" * 64,
            image_id="sha256:" + "a" * 64,
            workload_sha256=sha256_file(workload),
        )

    crlf = results.replace(b"\n", b"\r\n")
    (adapter / "results.csv").write_bytes(crlf)
    adapter_manifest["results_sha256"] = hashlib.sha256(crlf).hexdigest()
    (adapter / "result-manifest.json").write_bytes(canonical_json(adapter_manifest))
    with pytest.raises(RunError, match="LF line endings"):
        convert_adapter_result(
            adapter,
            tmp_path / "crlf",
            workload,
            target="thermofeel",
            cycles=1,
            configuration_sha256="b" * 64,
            image_id="sha256:" + "a" * 64,
            workload_sha256=sha256_file(workload),
        )


@pytest.mark.parametrize(
    ("float_type", "float_encoding", "arrow_type", "physical_encoding"),
    (
        ("float32", "byte_stream_split", pa.float32(), "BYTE_STREAM_SPLIT"),
        ("float32", "plain", pa.float32(), "PLAIN"),
        ("float64", "byte_stream_split", pa.float64(), "BYTE_STREAM_SPLIT"),
        ("float64", "plain", pa.float64(), "PLAIN"),
    ),
)
def test_vectorized_parquet_conversion_spans_batches_cycles_and_row_groups(
    tmp_path: Path,
    monkeypatch,
    float_type: str,
    float_encoding: str,
    arrow_type: object,
    physical_encoding: str,
) -> None:
    monkeypatch.setattr(parquet_module, "CSV_BLOCK_SIZE", 96)
    monkeypatch.setattr(parquet_module, "ROW_GROUP_SIZE", 2)
    monkeypatch.setattr(parquet_validation, "ROW_GROUP_SIZE", 2)
    workload = tmp_path / "workload.csv"
    workload.write_text("row_id,value\na,1\nb,2\nc,3\n", encoding="ascii")
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    results = _expanded_results(
        "cycle_ordinal,row_id,row_ordinal,status,value_c\n"
        "1,a,1,ok,30.5\n"
        "1,b,2,target-error,\n"
        "1,c,3,ok,31.5\n"
        "2,a,1,ok,32.5\n"
        "2,b,2,target-error,\n"
        "2,c,3,ok,33.5\n"
    )
    (adapter / "results.csv").write_bytes(results)
    (adapter / "result-manifest.json").write_bytes(
        canonical_json(
            {
                "cycles": 2,
                "format_version": 3,
                "image_id": "sha256:" + "a" * 64,
                "result_rows": 6,
                "results_sha256": hashlib.sha256(results).hexdigest(),
                "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
                "run_configuration_sha256": "b" * 64,
                "target_id": "thermofeel",
            }
        )
    )
    destination = tmp_path / "converted"

    converted = convert_adapter_result(
        adapter,
        destination,
        workload,
        target="thermofeel",
        cycles=2,
        configuration_sha256="b" * 64,
        image_id="sha256:" + "a" * 64,
        workload_sha256=sha256_file(workload),
        float_type=float_type,
        float_encoding=float_encoding,
    )

    assert converted["converter_id"] == "hsb-result-csv-to-parquet-v4"
    parquet = pq.ParquetFile(destination / "results.parquet")
    assert [parquet.metadata.row_group(index).num_rows for index in range(3)] == [2, 2, 2]
    assert parquet.schema_arrow.field("wbgt_c").type == arrow_type
    for group_index in range(parquet.metadata.num_row_groups):
        group = parquet.metadata.row_group(group_index)
        for column_index in (4, 6, 8):
            assert physical_encoding in group.column(column_index).encodings
    verified = verify_parquet_result(
        destination,
        workload=workload,
        cycles=2,
        float_type=float_type,
        float_encoding=float_encoding,
    )
    assert verified["parquet"] == {
        "float_encoding": float_encoding,
        "float_type": float_type,
    }
    assert verified["statuses"] == {
        component: {"ok": 4, "target-error": 2} for component in ("wbgt", "tg", "tnwb")
    }
    manifest_path = destination / "result-manifest.json"
    manifest = read_object(manifest_path)
    manifest["converter_id"] = "hsb-result-csv-to-parquet-v1"
    manifest_path.write_bytes(canonical_json(manifest))
    with pytest.raises(RunError, match="identity differs"):
        verify_parquet_result(destination, workload=workload, cycles=2)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("1,a,1,ok,\n", "successful wbgt is malformed"),
        ("1,a,1,target-error,30.5\n", "failed wbgt carries a value"),
        ("1,a,1,unknown,\n", "status differs"),
        ("1,b,1,ok,30.5\n", "identities differ"),
        ("1,a,1,ok,30.5\n1,a,1,ok,30.5\n", "extra rows"),
        ("", "coverage differs"),
    ],
)
def test_vectorized_parquet_conversion_rejects_invalid_batches(
    tmp_path: Path, body: str, message: str
) -> None:
    workload = tmp_path / "workload.csv"
    workload.write_text("row_id,value\na,1\n", encoding="ascii")
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    results = _expanded_results("cycle_ordinal,row_id,row_ordinal,status,value_c\n" + body)
    (adapter / "results.csv").write_bytes(results)
    (adapter / "result-manifest.json").write_bytes(
        canonical_json(
            {
                "cycles": 1,
                "format_version": 3,
                "image_id": "sha256:" + "a" * 64,
                "result_rows": body.count("\n"),
                "results_sha256": hashlib.sha256(results).hexdigest(),
                "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
                "run_configuration_sha256": "b" * 64,
                "target_id": "thermofeel",
            }
        )
    )

    with pytest.raises(RunError, match=message):
        convert_adapter_result(
            adapter,
            tmp_path / "converted",
            workload,
            target="thermofeel",
            cycles=1,
            configuration_sha256="b" * 64,
            image_id="sha256:" + "a" * 64,
            workload_sha256=sha256_file(workload),
        )


def test_diagnostics_are_converted_to_typed_parquet(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    workload.write_text("row_id,value\nera5-global-cell-2025010100,1\n", encoding="ascii")
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    results = _expanded_results(
        "cycle_ordinal,row_id,row_ordinal,status,value_c\n1,era5-global-cell-2025010100,1,ok,30.5\n"
    )
    diagnostics = (
        "cycle_ordinal,row_id,row_ordinal,input_status,irradiance_closure_mismatch,"
        "globe_reason,natural_wet_bulb_reason,globe_value_c,natural_wet_bulb_value_c,"
        "wbgt_value_c,supplied_wind_speed_m_s,measurement_height_m,reference_height_m,"
        "wind_speed_at_reference_height_m_s,effective_wind_speed_m_s,stability_class,"
        "power_law_exponent,stability_class_supplied,height_adjusted,"
        "minimum_wind_floor_applied\n"
        "1,era5-global-cell-2025010100,1,ok,false,converged,converged,32,25,30.5,1,10,2,"
        "1.5,1.5,neutral,0.2,false,true,false\n"
    ).encode("ascii")
    (adapter / "results.csv").write_bytes(results)
    (adapter / "diagnostics.csv").write_bytes(diagnostics)
    manifest = {
        "cycles": 1,
        "format_version": 3,
        "diagnostics_rows": 1,
        "diagnostics_sha256": hashlib.sha256(diagnostics).hexdigest(),
        "image_id": "sha256:" + "a" * 64,
        "result_rows": 1,
        "results_sha256": hashlib.sha256(results).hexdigest(),
        "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
        "run_configuration_sha256": "b" * 64,
        "target_id": "heatstress-jl",
    }
    (adapter / "result-manifest.json").write_bytes(canonical_json(manifest))
    destination = tmp_path / "converted"
    convert_adapter_result(
        adapter,
        destination,
        workload,
        target="heatstress-jl",
        cycles=1,
        configuration_sha256="b" * 64,
        image_id="sha256:" + "a" * 64,
        workload_sha256=sha256_file(workload),
    )
    verified = verify_parquet_result(destination)
    assert verified["diagnostics"]["path"] == "diagnostics.parquet"
    schema = pq.ParquetFile(destination / "diagnostics.parquet").schema_arrow
    assert schema.field("height_adjusted").type == pa.bool_()
    assert schema.field("wbgt_value_c").type == pa.float64()

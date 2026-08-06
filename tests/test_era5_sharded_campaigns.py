from __future__ import annotations

import csv
import hashlib
import threading
import warnings
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from heatstressbench.app import campaigns
from heatstressbench.app.campaigns import sharded as campaigns_sharded
from heatstressbench.app.data.era5.sharded import (
    SCHEMA_ID,
    execution_shards,
    sharded_bundle_id,
    verify_sharded_era5_dataset,
)
from heatstressbench.app.parquet import (
    DIAGNOSTIC_HEADER,
    PYARROW_VERSION,
    convert_adapter_result,
    verify_parquet_result,
)
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import BundleError, CampaignError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, sha256_file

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
    monkeypatch.setattr(campaigns_sharded, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))

    def inspect(reference: str) -> dict[str, object]:
        return {"reference": reference, "resolved_id": reference, "platform": dict(PLATFORM)}

    monkeypatch.setattr(campaigns_sharded, "inspect_image", inspect)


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

    def execute(command: list[str], timeout: int, name: str) -> Measurement:
        del timeout
        target = next(
            item
            for item in sorted(TARGETS, key=len, reverse=True)
            if name.startswith(f"hsb-campaign-{item}-")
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
        content = ["cycle_ordinal,row_id,row_ordinal,status,value_c\n"]
        for cycle in range(1, cycles + 1):
            content.extend(
                f"{cycle},{row_id},{ordinal},ok,30.5\n" for ordinal, row_id in enumerate(row_ids, 1)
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
            "image_id": image_id,
            "result_rows": len(row_ids) * cycles,
            "results_sha256": hashlib.sha256(results).hexdigest(),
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
        (output / "result-manifest.json").write_bytes(canonical_json(manifest))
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


def test_sharded_campaign_writes_parquet_and_preserves_v1_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    workloads: list[tuple[str, Path]] = []
    monkeypatch.setattr(
        campaigns_sharded,
        "run_process",
        _fake_process(calls=calls, workloads=workloads),
    )
    output = tmp_path / "campaign"
    result = campaigns.start(
        dataset,
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
    )
    assert result["status"] == "succeeded"
    assert calls == list(TARGETS) * 2
    for offset in range(0, len(workloads), len(TARGETS)):
        shard_workloads = dict(workloads[offset : offset + len(TARGETS)])
        assert len(set(shard_workloads.values())) == 4
        assert (
            shard_workloads["heatstress-r"]
            == shard_workloads["liljegren-c"]
            == shard_workloads["thermofeel"]
        )
    parquet_path = output / "results" / "2025-01-01" / "0001" / TARGETS[0]
    verified = verify_parquet_result(parquet_path)
    assert verified["result_rows"] == 48
    assert verified["pyarrow_version"] == PYARROW_VERSION
    schema = pq.ParquetFile(parquet_path / "results.parquet").schema_arrow
    assert schema == pa.schema(
        [
            pa.field("cycle_ordinal", pa.uint32(), nullable=False),
            pa.field("row_id", pa.string(), nullable=False),
            pa.field("row_ordinal", pa.uint32(), nullable=False),
            pa.field("status", pa.string(), nullable=False),
            pa.field("value_c", pa.float64(), nullable=True),
        ]
    )
    assert not (output / "workloads").exists()
    assert not (output / "maps").exists()
    state = campaigns_sharded.read_object(
        output / "state" / "2025-01-01" / "0001" / "thermofeel.json"
    )
    assert "materialization_sha256" in state["projection"]
    assert "canonical_sha256" not in state["projection"]
    calls.clear()
    assert campaigns.resume(output, verification_workers=2)["status"] == "succeeded"
    assert calls == []

    calls.clear()
    default_output = tmp_path / "campaign-default"
    default_result = campaigns.start(
        dataset,
        default_output,
        _images(),
        cycles=1,
    )
    assert default_result["execution"]["maximum_rows_per_shard"] == 1_055_544
    assert default_result["execution"]["timeout_seconds"] == 240
    assert default_result["execution"]["diagnostics"] is False
    assert default_result["scheduler"] == {
        "maximum_materializers": 1,
        "maximum_workers": 1,
        "mode": "shard-affine-direct-csv-v2",
        "timings": "operational-only",
    }
    assert calls == list(TARGETS)

    with pytest.raises(CampaignError, match="at least 24"):
        campaigns.start(
            dataset,
            tmp_path / "campaign-invalid",
            _images(),
            cycles=1,
            timeout=5,
            maximum_rows_per_shard=23,
        )
    with pytest.raises(CampaignError, match="maximum workers must be positive"):
        campaigns.start(
            dataset,
            tmp_path / "campaign-invalid-workers",
            _images(),
            cycles=1,
            timeout=5,
            maximum_workers=0,
        )
    with pytest.raises(CampaignError, match="maximum materializers must be positive"):
        campaigns.start(
            dataset,
            tmp_path / "campaign-invalid-materializers",
            _images(),
            cycles=1,
            timeout=5,
            maximum_materializers=0,
        )


def test_sharded_campaign_can_select_targets(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process(calls=calls))
    output = tmp_path / "campaign"
    selected = TARGETS[1:]

    result = campaigns.start(
        dataset,
        output,
        {target: image for target, image in _images().items() if target in selected},
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        target_order=selected,
    )

    assert result["execution"]["target_order"] == list(selected)
    assert set(result["targets"]) == set(selected)
    assert calls == list(selected) * 2
    assert not (output / "state" / "2025-01-01" / "0001" / f"{TARGETS[0]}.json").exists()
    assert campaigns.verify(output)["status"] == "succeeded"
    assert campaigns.resume(output)["status"] == "succeeded"


def test_sharded_campaign_can_enable_heatstress_jl_diagnostics(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process())
    output = tmp_path / "campaign"

    result = campaigns.start(
        dataset,
        output,
        _images(),
        cycles=1,
        timeout=5,
        diagnostics=True,
    )

    assert result["execution"]["diagnostics"] is True
    heatstress_jl = output / "results" / "2025-01-01" / "0001" / "heatstress-jl"
    assert verify_parquet_result(heatstress_jl)["diagnostics"] is not None
    assert (heatstress_jl / "diagnostics.parquet").is_file()


def test_campaign_date_range_limits_shards_and_is_reapplied(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(
        tmp_path / "dataset",
        (date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)),
    )
    calls: list[str] = []
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process(calls=calls))
    output = tmp_path / "campaign"

    result = campaigns.start(
        dataset,
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        verification_workers=2,
        date_from=date(2025, 1, 2),
        date_to=date(2025, 1, 2),
    )

    assert result["execution"]["date_range"] == {
        "end": "2025-01-02",
        "start": "2025-01-02",
    }
    assert calls == list(TARGETS) * 2
    assert {path.name for path in (output / "results").iterdir()} == {"2025-01-02"}
    assert campaigns.verify(output, verification_workers=2)["status"] == "succeeded"
    assert campaigns.resume(output)["status"] == "succeeded"

    with pytest.raises(CampaignError, match="ordered start and end"):
        campaigns.start(
            dataset,
            tmp_path / "missing-end",
            _images(),
            cycles=1,
            timeout=5,
            date_from=date(2025, 1, 2),
        )
    with pytest.raises(CampaignError, match="unavailable or incomplete"):
        campaigns.start(
            dataset,
            tmp_path / "missing-day",
            _images(),
            cycles=1,
            timeout=5,
            date_from=date(2025, 1, 3),
            date_to=date(2025, 1, 4),
        )


def test_failed_unit_is_resumed_without_reexecuting_successes(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process(failures, calls))
    output = tmp_path / "campaign"
    with pytest.raises(CampaignError, match="failed execution units"):
        campaigns.start(
            dataset,
            output,
            _images(),
            cycles=1,
            timeout=5,
            maximum_rows_per_shard=48,
            maximum_workers=2,
        )
    assert sorted(calls) == sorted(TARGETS * 2)
    assert campaigns.verify(output)["status"] == "failed"
    calls.clear()
    assert campaigns.resume(output)["status"] == "succeeded"
    assert calls == ["heatstress-jl"]


def test_serial_and_concurrent_durable_results_are_identical(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset", (date(2025, 1, 1), date(2025, 1, 2)))
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process())
    serial = tmp_path / "serial"
    concurrent = tmp_path / "concurrent"

    campaigns.start(
        dataset,
        serial,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        maximum_workers=1,
    )
    campaigns.start(
        dataset,
        concurrent,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=48,
        maximum_materializers=2,
        maximum_workers=3,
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
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process(calls=calls))
    output = tmp_path / "campaign"
    campaigns.start(
        dataset,
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=1_000_000,
    )
    state_path = output / "state" / "2025-01-01" / "0001" / "thermofeel.json"
    state = campaigns_sharded.read_object(state_path)
    state.update({"failure": None, "result": None, "status": "running"})
    state["attempts"][-1]["completed_at_utc"] = None
    state_path.write_bytes(canonical_json(state))
    campaign_path = output / "campaign.json"
    campaign = campaigns_sharded.read_object(campaign_path)
    campaign.update({"completed_at_utc": datetime.now(UTC).isoformat(), "status": "failed"})
    campaign_path.write_bytes(canonical_json(campaign))
    calls.clear()
    assert campaigns.resume(output)["status"] == "succeeded"
    assert calls == []


def test_campaign_verification_rejects_corrupted_parquet(tmp_path: Path, monkeypatch) -> None:
    dataset = _dataset(tmp_path / "dataset")
    monkeypatch.setattr(campaigns_sharded, "run_process", _fake_process())
    output = tmp_path / "campaign"
    campaigns.start(
        dataset,
        output,
        _images(),
        cycles=1,
        timeout=5,
        maximum_rows_per_shard=1_000_000,
    )
    result = output / "results" / "2025-01-01" / "0001" / "thermofeel" / "results.parquet"
    result.write_bytes(result.read_bytes() + b"tamper")
    with pytest.raises(CampaignError, match="identity"):
        campaigns.verify(output)


def test_parquet_conversion_is_deterministic_and_rejects_bad_values(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    workload.write_text(
        "row_id,air_temperature_c\nera5-global-cell-2025010100,30\n", encoding="ascii"
    )
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    results = b"cycle_ordinal,row_id,row_ordinal,status,value_c\n1,era5-global-cell-2025010100,1,ok,30.5\n"
    (adapter / "results.csv").write_bytes(results)
    adapter_manifest = {
        "cycles": 1,
        "image_id": "sha256:" + "a" * 64,
        "result_rows": 1,
        "results_sha256": hashlib.sha256(results).hexdigest(),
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
    with pytest.raises(CampaignError, match="identities differ"):
        verify_parquet_result(destination, workload=changed_workload, cycles=1)
    with pytest.raises(CampaignError, match="coverage inputs are incomplete"):
        verify_parquet_result(destination, workload=workload)

    bad = results.replace(b"30.5", b"nan")
    (adapter / "results.csv").write_bytes(bad)
    adapter_manifest["results_sha256"] = hashlib.sha256(bad).hexdigest()
    (adapter / "result-manifest.json").write_bytes(canonical_json(adapter_manifest))
    with pytest.raises(CampaignError, match="non-finite"):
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
    with pytest.raises(CampaignError, match="LF line endings"):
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


def test_diagnostics_are_converted_to_typed_parquet(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    workload.write_text("row_id,value\nera5-global-cell-2025010100,1\n", encoding="ascii")
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    results = b"cycle_ordinal,row_id,row_ordinal,status,value_c\n1,era5-global-cell-2025010100,1,ok,30.5\n"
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
        "diagnostics_rows": 1,
        "diagnostics_sha256": hashlib.sha256(diagnostics).hexdigest(),
        "image_id": "sha256:" + "a" * 64,
        "result_rows": 1,
        "results_sha256": hashlib.sha256(results).hexdigest(),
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

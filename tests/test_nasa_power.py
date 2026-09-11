from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from heatstressbench.app import provenance
from heatstressbench.app.analysis.results import COMPARISON_RESULT_SCHEMA_ID, RESULT_HEADER
from heatstressbench.app.data.generator_n.serialization import canonical_json_bytes, sha256_hex
from heatstressbench.app.data.nasa_power import (
    PARAMETERS,
    acquire_nasa_power,
    build_nasa_power_bundle,
    requests,
    verify_nasa_power_bundle,
)
from heatstressbench.app.data.nasa_power import source as nasa_power_source
from heatstressbench.app.data.nasa_power.sharded import ADAPTER
from heatstressbench.app.data.nasa_power.source import (
    LOCATIONS,
    _normalized_radiation_partition,
    expected_rows,
)
from heatstressbench.app.data.sharded import prepare_dataset
from heatstressbench.app.parquet import verify_parquet_result
from heatstressbench.app.run import engine as runs
from heatstressbench.app.run import lifecycle, performance
from heatstressbench.app.run import state as run_state
from heatstressbench.app.run.engine import execution as run_execution
from heatstressbench.app.run.engine import recovery as run_recovery
from heatstressbench.app.run.resolution import require_nasa_power_wind_heights
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.app.wind import CONFIGURABLE_WIND_TERRAIN_TARGETS
from heatstressbench.errors import BundleError, RunError, VerificationError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, sha256_file

TEST_START = date(2025, 3, 15)
TEST_END = date(2025, 3, 28)
SPECIFICATIONS = requests(TEST_START, TEST_END)
EXPECTED_REQUESTS = len(SPECIFICATIONS)
EXPECTED_ROWS = expected_rows(SPECIFICATIONS)


class _Response:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.content


def _payload(
    start: str,
    end: str,
    *,
    fill_first: bool = False,
    api_version: str = "v2.9.6",
) -> bytes:
    first = datetime.strptime(start, "%Y%m%d")
    last = datetime.strptime(end, "%Y%m%d")
    hours = ((last - first).days + 1) * 24
    series: dict[str, dict[str, float]] = {}
    values = {
        "T2M": 30.0,
        "T2MDEW": 20.0,
        "RH2M": 55.0,
        "PS": 100.5,
        "WS2M": 1.5,
        "WS10M": 2.0,
        "ALLSKY_SFC_SW_DWN": 500.0,
        "ALLSKY_SFC_SW_DIFF": 200.0,
    }
    for parameter in PARAMETERS:
        series[parameter] = {
            (first + timedelta(hours=hour)).strftime("%Y%m%d%H"): value
            for hour, value in ((ordinal, values[parameter]) for ordinal in range(hours))
        }
    if fill_first:
        series["T2M"][first.strftime("%Y%m%d%H")] = -999
    return json.dumps(
        {
            "header": {
                "api": {"name": "POWER Hourly API", "version": api_version},
                "end": end,
                "fill_value": -999,
                "sources": ["SYN1DEG", "MERRA2", "POWER"],
                "start": start,
                "time_standard": "UTC",
            },
            "parameters": {
                "T2M": {"longname": "Temperature at 2 Meters", "units": "C"},
                "T2MDEW": {"longname": "Dew/Frost Point at 2 Meters", "units": "C"},
                "RH2M": {"longname": "Relative Humidity at 2 Meters", "units": "%"},
                "PS": {"longname": "Surface Pressure", "units": "kPa"},
                "WS2M": {"longname": "Wind Speed at 2 Meters", "units": "m/s"},
                "WS10M": {"longname": "Wind Speed at 10 Meters", "units": "m/s"},
                "ALLSKY_SFC_SW_DWN": {
                    "longname": "All Sky Surface Shortwave Downward Irradiance",
                    "units": "W m-2",
                },
                "ALLSKY_SFC_SW_DIFF": {
                    "longname": "All Sky Surface Shortwave Diffuse Irradiance",
                    "units": "W m-2",
                },
            },
            "properties": {"parameter": series},
        },
        separators=(",", ":"),
    ).encode("ascii")


def _source_notes(path: Path) -> None:
    path.write_bytes(
        canonical_json_bytes(
            {
                "format_version": 1,
                "license": "CC0-1.0",
                "note": "Synthetic test source notes.",
            }
        )
    )


def test_frozen_requests_are_complete_and_canonical() -> None:
    specifications = SPECIFICATIONS
    assert len(specifications) == EXPECTED_REQUESTS
    assert len({item.filename for item in specifications}) == EXPECTED_REQUESTS
    assert "time-standard=UTC" in specifications[0].url
    assert "parameters=T2M,T2MDEW,RH2M,PS,WS2M,WS10M" in specifications[0].url


def test_requests_support_inclusive_cross_year_month_ranges() -> None:
    specifications = requests(date(2024, 12, 1), date(2025, 1, 31))
    assert len(specifications) == len(LOCATIONS) * 2
    assert {item.location_id for item in specifications} == {item[0] for item in LOCATIONS}
    assert specifications[0].window_id == "2024-12"
    assert specifications[1].window_id == "2025-01"
    assert expected_rows(specifications) == 12 * (31 + 31) * 24
    with pytest.raises(BundleError, match="starts at 2001-01"):
        requests(date(2000, 12, 1), date(2001, 1, 31))
    assert expected_rows(requests(date(2024, 2, 28), date(2024, 3, 1))) == 12 * 3 * 24


def test_obsolete_acquisition_requires_non_destructive_wind_height_redownload(
    tmp_path: Path,
) -> None:
    acquisition = tmp_path / "obsolete"
    acquisition.mkdir()
    record = nasa_power_source.request_record(SPECIFICATIONS)
    record["parameters"] = [value for value in record["parameters"] if value != "WS2M"]
    (acquisition / "requests.json").write_bytes(canonical_json(record))

    with pytest.raises(
        RunError,
        match=(
            r"lacks required WS2M and WS10M.*"
            r"obsolete-wind-heights --from 2025-03 --to 2025-03"
        ),
    ):
        require_nasa_power_wind_heights(acquisition)


@pytest.mark.parametrize(
    ("ghi", "dhi", "expected"),
    [
        ("500", "200", ("300", "200", "0.6")),
        ("500", "500", ("0", "500", "0")),
        ("500", "600", ("0", "500", "0")),
        ("1", "0.2", ("0", "1", "0")),
        ("0.5", "0.1", ("0", "0.5", "0")),
        ("0", "0", ("0", "0", "0")),
        ("0.8", "0.7", ("0", "0.8", "0")),
    ],
)
def test_normalized_radiation_partition_policy(
    ghi: str, dhi: str, expected: tuple[str, str, str]
) -> None:
    result = _normalized_radiation_partition(Decimal(ghi), Decimal(dhi))
    assert tuple(str(value) for value in result) == expected


def test_low_ghi_boundary_discards_positive_direct_noise() -> None:
    direct, diffuse, fraction = _normalized_radiation_partition(Decimal("1"), Decimal("0.2"))
    assert (direct, diffuse, fraction) == (Decimal(0), Decimal(1), Decimal(0))


def test_acquire_build_and_verify_promoted_bundle(tmp_path: Path) -> None:
    specifications = iter(SPECIFICATIONS)

    def opener(url: str) -> _Response:
        specification = next(specifications)
        assert url == specification.url
        return _Response(_payload(specification.start, specification.end, api_version="v-next"))

    acquisition = tmp_path / "acquisition"
    acquire_nasa_power(
        acquisition,
        start=TEST_START,
        end=TEST_END,
        accessed_at=datetime(2026, 7, 31, tzinfo=UTC),
        opener=opener,
    )
    rights = tmp_path / "source-notes.json"
    _source_notes(rights)
    bundle = tmp_path / "bundle"
    summary = build_nasa_power_bundle(
        acquisition,
        rights,
        bundle,
        created_at=datetime(2026, 7, 31, tzinfo=UTC),
    )
    assert summary.row_count == EXPECTED_ROWS
    assert verify_nasa_power_bundle(bundle) == summary
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    assert manifest["source_metadata"][0]["api_version"] == "v-next"

    workload = (bundle / "workload.csv").read_text(encoding="ascii")
    rows = list(csv.DictReader(io.StringIO(workload, newline="")))
    assert len(rows) == EXPECTED_ROWS
    first = rows[0]
    assert first["row_id"] == "power-singapore-2025031500"
    assert first["interval_start_utc"] == "2025-03-15T00:00:00Z"
    assert first["solar_geometry_time_utc"] == "2025-03-15T00:30:00Z"
    assert first["pressure_hpa"] == "1005.000000"
    assert first["direct_horizontal_w_m2"] == "300.000000"
    assert first["dhi_w_m2"] == "200.000000"
    assert first["normalized_dhi_w_m2"] == "200.000000"
    assert first["direct_fraction"] == "0.600000000"

    with (bundle / "workload.csv").open("ab") as stream:
        stream.write(b"tamper\n")
    with pytest.raises(VerificationError, match="digest differs"):
        verify_nasa_power_bundle(bundle)


def test_acquisition_resumes_verified_monthly_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nasa_power_source.time, "sleep", lambda _: None)
    completed = 0

    def interrupted(url: str) -> _Response:
        nonlocal completed
        if completed == 2:
            raise OSError("connection lost")
        specification = SPECIFICATIONS[completed]
        assert url == specification.url
        completed += 1
        return _Response(_payload(specification.start, specification.end))

    acquisition = tmp_path / "acquisition"
    with pytest.raises(BundleError, match="NASA POWER request failed"):
        acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=interrupted)

    partial = tmp_path / ".acquisition.partial"
    assert not acquisition.exists()
    assert len(list((partial / "raw").iterdir())) == 2
    assert len(list((partial / ".checkpoint").iterdir())) == 2

    resumed = iter(SPECIFICATIONS[2:])
    resumed_urls: list[str] = []

    def opener(url: str) -> _Response:
        specification = next(resumed)
        assert url == specification.url
        resumed_urls.append(url)
        return _Response(_payload(specification.start, specification.end))

    acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=opener)

    assert resumed_urls == [item.url for item in SPECIFICATIONS[2:]]
    assert not partial.exists()
    assert not (acquisition / ".checkpoint").exists()
    assert len(list((acquisition / "raw").iterdir())) == EXPECTED_REQUESTS


def test_acquisition_rejects_a_different_resume_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nasa_power_source.time, "sleep", lambda _: None)

    def interrupted(_: str) -> _Response:
        raise OSError("connection lost")

    acquisition = tmp_path / "acquisition"
    with pytest.raises(BundleError, match="NASA POWER request failed"):
        acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=interrupted)
    with pytest.raises(BundleError, match="request plan differs"):
        acquire_nasa_power(
            acquisition,
            start=date(2025, 4, 1),
            end=date(2025, 4, 30),
            opener=interrupted,
        )


def test_acquisition_recovers_completed_partial_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    specifications = iter(SPECIFICATIONS)

    def opener(url: str) -> _Response:
        specification = next(specifications)
        assert url == specification.url
        return _Response(_payload(specification.start, specification.end))

    acquisition = tmp_path / "acquisition"
    partial = tmp_path / ".acquisition.partial"
    original_replace = Path.replace
    fail_promotion = True

    def replace(path: Path, target: Path) -> Path:
        if fail_promotion and path == partial and target == acquisition:
            raise OSError("promotion interrupted")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="promotion interrupted"):
        acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=opener)

    fail_promotion = False

    def unexpected_download(_: str) -> _Response:
        raise AssertionError("completed responses must not be downloaded again")

    acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=unexpected_download)
    assert acquisition.is_dir()
    assert not partial.exists()


def test_fill_value_is_explicitly_rejected_without_imputation(tmp_path: Path) -> None:
    specifications = iter(SPECIFICATIONS)
    first_call = True

    def opener(url: str) -> _Response:
        nonlocal first_call
        specification = next(specifications)
        assert url == specification.url
        content = _payload(specification.start, specification.end, fill_first=first_call)
        first_call = False
        return _Response(content)

    acquisition = tmp_path / "acquisition"
    acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=opener)
    rights = tmp_path / "source-notes.json"
    _source_notes(rights)
    bundle = tmp_path / "bundle"
    summary = build_nasa_power_bundle(acquisition, rights, bundle)
    assert summary.row_count == EXPECTED_ROWS - 1
    assert summary.rejected_row_count == 1
    assert "fill-value" in (bundle / "rejections.csv").read_text(encoding="ascii")


def _annual_bundle(tmp_path: Path) -> Path:
    start = date(2024, 12, 31)
    end = date(2025, 1, 1)
    specifications = iter(requests(start, end))

    def opener(url: str) -> _Response:
        specification = next(specifications)
        assert url == specification.url
        return _Response(_payload(specification.start, specification.end))

    acquisition = tmp_path / "annual-acquisition"
    acquire_nasa_power(acquisition, start=start, end=end, opener=opener)
    bundle = tmp_path / "annual-bundle"
    build_nasa_power_bundle(acquisition, None, bundle)
    return bundle


def _images() -> dict[str, dict[str, object]]:
    return {
        target: {
            "reference": f"hsb/{target}:test",
            "resolved_id": f"sha256:{ordinal:064x}",
            "platform": {"architecture": "amd64", "os": "linux", "variant": None},
        }
        for ordinal, target in enumerate(TARGETS, 1)
    }


def _mount(command: list[str], destination: str) -> Path:
    value = next(item for item in command if f",dst={destination}" in item)
    return Path(value.split(",src=", 1)[1].split(",dst=", 1)[0])


def _fake_process(calls: list[str], fail_once: set[str] | None = None):
    lock = threading.Lock()
    failures = fail_once if fail_once is not None else set()

    def execute(command: list[str], timeout: int, name: str, **_: object) -> Measurement:
        del timeout
        target = next(
            item
            for item in sorted(TARGETS, key=len, reverse=True)
            if name.startswith(f"hsb-run-{item}-")
        )
        with lock:
            calls.append(target)
            should_fail = target in failures
            failures.discard(target)
        if should_fail:
            return Measurement(1, 1, False, 0)
        output = _mount(command, "/output")
        workload = _mount(command, "/input/workload.csv")
        configuration = _mount(command, "/input/run-config.json")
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
        (output / "adapter-report.json").write_bytes(
            canonical_json(
                {
                    "cycles": cycles,
                    "format_version": 2,
                    "image_id": image_id,
                    "result_rows": len(row_ids) * cycles,
                    "results_sha256": hashlib.sha256(results).hexdigest(),
                    "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
                    "run_configuration_sha256": sha256_file(configuration),
                    "target_id": target,
                }
            )
        )
        return Measurement(1, 0, False, 0)

    return execute


def test_bundle_declares_line_aligned_annual_partitions(tmp_path: Path) -> None:
    bundle = _annual_bundle(tmp_path)
    summary = verify_nasa_power_bundle(bundle)
    manifest = json.loads((bundle / "manifest.json").read_bytes())

    assert manifest["schema_id"] == "hsb-wbgt-nasa-power-hourly-sharded-v2"
    assert [item["id"] for item in manifest["partitions"]] == ["2024", "2025"]
    assert [item.candidate_rows for item in summary.partitions] == [288, 288]
    workload = (bundle / "workload.csv").read_bytes()
    for partition in summary.partitions:
        start, end = partition.ranges["workload"]
        selected = workload[start:end]
        assert selected.endswith(b"\n")
        assert selected.count(b"\n") == partition.row_count
        assert all(
            line.split(b",", 4)[3].startswith(str(partition.year).encode("ascii"))
            for line in selected.splitlines()
        )


def test_bundle_and_adapter_support_exact_date_selection(tmp_path: Path) -> None:
    complete = _annual_bundle(tmp_path)
    dataset = ADAPTER.verify_selected_dataset(complete, date(2025, 1, 1), date(2025, 1, 1))
    shards = ADAPTER.execution_shards(dataset, 1_000)

    assert ADAPTER.result_format == "parquet"
    assert ADAPTER.process_safe_materialization is True
    assert [ADAPTER.shard_id(item) for item in shards] == ["nasa-power-2025"]
    assert ADAPTER.shard_record(shards[0]) == {
        "candidate_rows": 288,
        "date_from": "2025-01-01",
        "date_to": "2025-01-01",
        "id": "nasa-power-2025",
        "ordinal": 1,
        "partition": "2025",
    }
    materialized = ADAPTER.materialize_target_shards(
        dataset, shards[0], tmp_path / "materialized", ("heatstress",)
    )
    assert materialized.row_count == 288
    assert materialized.rejected_rows == 0
    assert materialized.targets["heatstress"].row_count == 288
    native_two_metre = ADAPTER.materialize_target_shards(
        dataset,
        shards[0],
        tmp_path / "materialized-2m",
        ("heatstress",),
        {"heatstress": 2},
    )
    with native_two_metre.targets["heatstress"].path.open(encoding="ascii", newline="") as stream:
        assert next(csv.DictReader(stream))["wind_speed_m_s"] == "1.500000"
    with pytest.raises(BundleError, match="unavailable or incomplete"):
        ADAPTER.verify_selected_dataset(complete, date(2023, 12, 31), date(2024, 1, 1))
    with pytest.raises(RunError, match="exceeds the maximum row limit"):
        ADAPTER.execution_shards(dataset, 287)

    selected = tmp_path / "selected-bundle"
    selected_summary = build_nasa_power_bundle(
        complete,
        complete / "source-notes.json",
        selected,
        start=date(2025, 1, 1),
        end=date(2025, 1, 1),
    )
    assert [(item.year, item.candidate_rows) for item in selected_summary.partitions] == [
        (2025, 288)
    ]
    assert verify_nasa_power_bundle(selected) == selected_summary


def test_two_year_run_writes_annual_parquet_and_performance_combines_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _annual_bundle(tmp_path)
    identity = {
        "git_commit": "a" * 40,
        "source": "environment",
        "source_state": "clean",
        "version": "1.0.0.dev0",
    }
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(identity))
    monkeypatch.setattr(
        run_recovery,
        "inspect_image",
        lambda reference: {
            "platform": {"architecture": "amd64", "os": "linux", "variant": None},
            "reference": reference,
            "resolved_id": reference,
        },
    )
    calls: list[str] = []
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls))
    prepared = prepare_dataset(bundle)
    output = tmp_path / "run"

    result = runs.start(
        prepared,
        output,
        _images(),
        cycles=1,
        timeout=5,
        pairwise=True,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert result["execution"]["result_format"] == "parquet"
    assert [item["partition"] for item in result["execution"]["shard_order"]] == [
        "2024",
        "2025",
    ]
    assert calls == list(TARGETS) * 2
    for year in (2024, 2025):
        for target in TARGETS:
            destination = output / "results" / str(year) / "0001" / target
            assert verify_parquet_result(destination)["result_rows"] == 288
    assert runs.verify(output, workers=2)["status"] == "succeeded"
    finalized = lifecycle.finalize(output, pairwise=True)
    assert "state" not in finalized
    assert (output / "analysis" / "pairwise" / "pairwise-summary.csv").is_file()

    performance_output = tmp_path / "performance"
    performance_manifest = performance.prepare(
        prepared,
        performance_output,
        _images(),
        target_order=TARGETS,
        rounds=1,
        warmup_cycles=0,
        cycles=1,
        cpu=None,
        timeout=5,
        maximum_rows_per_shard=1_055_544,
        input_bytes=None,
        dataset_availability="bundled",
        wind_terrains=dict.fromkeys(
            CONFIGURABLE_WIND_TERRAIN_TARGETS.intersection(TARGETS), "urban"
        ),
    )
    assert performance_manifest["execution"]["result_format"] == "csv"
    assert [item["partition"] for item in performance_manifest["execution"]["shard_order"]] == [
        "2024",
        "2025",
    ]
    assert {item["rows"] for item in performance_manifest["execution"]["workloads"].values()} == {
        576
    }


def test_two_year_resume_reexecutes_only_failed_target_year(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _annual_bundle(tmp_path)
    identity = {
        "git_commit": "a" * 40,
        "source": "environment",
        "source_state": "clean",
        "version": "1.0.0.dev0",
    }
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(identity))
    monkeypatch.setattr(
        run_recovery,
        "inspect_image",
        lambda reference: {
            "platform": {"architecture": "amd64", "os": "linux", "variant": None},
            "reference": reference,
            "resolved_id": reference,
        },
    )
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls, failures))
    output = tmp_path / "run"

    with pytest.raises(RunError, match="failed execution units"):
        runs.start(
            prepare_dataset(bundle),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    failed = [key for key, value in run_state.iter_units(output) if value["status"] == "failed"]
    assert len(failed) == 1

    calls.clear()
    assert runs.resume(output)["status"] == "succeeded"
    assert calls == ["heatstress-jl"]


@pytest.fixture(scope="module")
def verified_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tmp_path = tmp_path_factory.mktemp("nasa-power-bundle")
    specifications = iter(SPECIFICATIONS)

    def opener(url: str) -> _Response:
        specification = next(specifications)
        assert url == specification.url
        return _Response(_payload(specification.start, specification.end))

    acquisition = tmp_path / "acquisition"
    acquire_nasa_power(acquisition, start=TEST_START, end=TEST_END, opener=opener)
    rights = tmp_path / "source-notes.json"
    _source_notes(rights)
    bundle = tmp_path / "bundle"
    build_nasa_power_bundle(acquisition, rights, bundle)
    verify_nasa_power_bundle(bundle)
    return bundle


@pytest.mark.parametrize(
    "relative",
    [
        "raw/singapore-2025-03.json",
        "acquisition.json",
        "source-notes.json",
        "requests.json",
        "workload.csv",
        "rejections.csv",
        "row-digests.csv",
        "manifest.json",
    ],
)
def test_verification_rejects_one_byte_tamper(
    verified_bundle: Path, tmp_path: Path, relative: str
) -> None:
    bundle = tmp_path / f"tampered-{relative.replace('/', '-')}"
    shutil.copytree(verified_bundle, bundle)
    path = bundle / relative
    content = path.read_bytes()
    path.write_bytes(bytes([content[0] ^ 1]) + content[1:])
    with pytest.raises(VerificationError):
        verify_nasa_power_bundle(bundle)


def _rewrite_canonical(path: Path, payload: object) -> None:
    path.write_bytes(canonical_json_bytes(payload))


def _rebind_raw_mutation(bundle: Path, relative: str, payload: dict[str, object]) -> None:
    raw_path = bundle / relative
    raw_path.write_bytes(json.dumps(payload, separators=(",", ":")).encode("ascii"))
    raw_record = {
        "bytes": raw_path.stat().st_size,
        "path": relative,
        "sha256": sha256_hex(raw_path.read_bytes()),
    }
    acquisition_path = bundle / "acquisition.json"
    acquisition = json.loads(acquisition_path.read_bytes())
    acquisition["artifacts"] = [
        raw_record if item["path"] == relative else item for item in acquisition["artifacts"]
    ]
    _rewrite_canonical(acquisition_path, acquisition)
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["records"]["acquisition"]["sha256"] = sha256_hex(acquisition_path.read_bytes())
    manifest["records"]["responses"] = [
        raw_record if item["path"] == relative else item
        for item in manifest["records"]["responses"]
    ]
    _rewrite_canonical(manifest_path, manifest)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("units", "kelvin"),
        ("lineage", ["OTHER"]),
        ("fill", -9999),
    ],
)
def test_verification_rejects_rebound_source_identity_changes(
    verified_bundle: Path, tmp_path: Path, field: str, value: object
) -> None:
    bundle = tmp_path / field
    shutil.copytree(verified_bundle, bundle)
    relative = "raw/singapore-2025-03.json"
    payload = json.loads((bundle / relative).read_bytes())
    if field == "units":
        payload["parameters"]["T2M"]["units"] = value
    elif field == "lineage":
        payload["header"]["sources"] = value
    else:
        payload["header"]["fill_value"] = value
    _rebind_raw_mutation(bundle, relative, payload)
    with pytest.raises(VerificationError, match="metadata differs"):
        verify_nasa_power_bundle(bundle)


def test_verification_rejects_removed_and_extra_raw_files(
    verified_bundle: Path, tmp_path: Path
) -> None:
    removed = tmp_path / "removed"
    shutil.copytree(verified_bundle, removed)
    (removed / "raw/singapore-2025-03.json").unlink()
    with pytest.raises(VerificationError, match="paths differ"):
        verify_nasa_power_bundle(removed)

    extra = tmp_path / "extra"
    shutil.copytree(verified_bundle, extra)
    (extra / "raw/unmanifested.json").write_bytes(b"{}")
    with pytest.raises(VerificationError, match="paths differ"):
        verify_nasa_power_bundle(extra)


def test_verification_rejects_canonical_manifest_field_drift(
    verified_bundle: Path, tmp_path: Path
) -> None:
    bundle = tmp_path / "manifest-field"
    shutil.copytree(verified_bundle, bundle)
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["created_at_utc"] = "not-a-time"
    _rewrite_canonical(manifest_path, manifest)
    with pytest.raises(VerificationError, match="manifest contract differs"):
        verify_nasa_power_bundle(bundle)


def test_verification_rejects_duplicate_paths_and_acquisition_digest_mismatch(
    verified_bundle: Path, tmp_path: Path
) -> None:
    duplicated = tmp_path / "duplicated"
    shutil.copytree(verified_bundle, duplicated)
    acquisition_path = duplicated / "acquisition.json"
    acquisition = json.loads(acquisition_path.read_bytes())
    acquisition["artifacts"][-1] = acquisition["artifacts"][0]
    _rewrite_canonical(acquisition_path, acquisition)
    manifest_path = duplicated / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["records"]["acquisition"]["sha256"] = sha256_hex(acquisition_path.read_bytes())
    _rewrite_canonical(manifest_path, manifest)
    with pytest.raises(VerificationError, match=r"duplicated|paths differ"):
        verify_nasa_power_bundle(duplicated)

    mismatch = tmp_path / "mismatch"
    shutil.copytree(verified_bundle, mismatch)
    acquisition_path = mismatch / "acquisition.json"
    acquisition = json.loads(acquisition_path.read_bytes())
    acquisition["artifacts"][0]["sha256"] = "0" * 64
    _rewrite_canonical(acquisition_path, acquisition)
    manifest_path = mismatch / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["records"]["acquisition"]["sha256"] = sha256_hex(acquisition_path.read_bytes())
    _rewrite_canonical(manifest_path, manifest)
    with pytest.raises(VerificationError, match="binding differs"):
        verify_nasa_power_bundle(mismatch)

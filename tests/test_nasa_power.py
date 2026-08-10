from __future__ import annotations

import csv
import io
import json
import shutil
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from heatstressbench.app.data.generator_n.serialization import canonical_json_bytes, sha256_hex
from heatstressbench.app.data.nasa_power import (
    PARAMETERS,
    acquire_nasa_power,
    build_nasa_power_bundle,
    requests,
    verify_nasa_power_bundle,
)
from heatstressbench.app.data.nasa_power.source import (
    LOCATIONS,
    _normalized_radiation_partition,
    expected_rows,
)
from heatstressbench.errors import BundleError, VerificationError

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
    assert "parameters=T2M,T2MDEW,RH2M,PS,WS10M" in specifications[0].url


def test_requests_support_inclusive_cross_year_month_ranges() -> None:
    specifications = requests(date(2024, 12, 1), date(2025, 1, 31))
    assert len(specifications) == len(LOCATIONS) * 2
    assert {item.location_id for item in specifications} == {item[0] for item in LOCATIONS}
    assert specifications[0].window_id == "2024-12"
    assert specifications[1].window_id == "2025-01"
    assert expected_rows(specifications) == 12 * (31 + 31) * 24
    with pytest.raises(BundleError, match="starts at 2001-01"):
        requests(date(2000, 12, 1), date(2001, 1, 31))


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

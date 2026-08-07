from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from heatstressbench.app.data.adapters import wbgt_bundle
from heatstressbench.app.data.decomposition import (
    DESIGN_CASES_FILENAME,
    DESIGN_FILENAME,
    FACTORS,
    INTERACTION_REGISTRY,
    MANIFEST_FILENAME,
    WORKLOAD_FILENAME,
    generate_decomposition_bundle,
    project_decomposition_workload,
    verify_decomposition_bundle,
)
from heatstressbench.app.data.sharded import adapter_for_manifest
from heatstressbench.errors import BundleError


def test_decomposition_bundle_known_answer(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    summary = generate_decomposition_bundle(root)

    assert summary.row_count == 8_217
    assert summary.case_count == 8_234
    assert summary.omitted_cases == 578
    assert (
        summary.manifest_sha256
        == "080af1792b0a7e526d514e7f4ef9d1da7c2036353fd9a08b3317d8188b4f4a43"
    )
    assert summary.schema_id == "hsb-wbgt-decomposition-sweep-v2"
    assert summary.recipe_id == "decomposition-sweep-v2"
    assert verify_decomposition_bundle(root) == summary
    manifest = json.loads((root / MANIFEST_FILENAME).read_text())
    assert manifest["artifacts"] == {
        "design-cases.csv": "a038e12d1aa4590689bbca53a1286711998438639ee35c224988bcab6efd66a8",
        "design.json": "dfc4d2b5548730759a2ab3af966dd29eadb509816a91f9a6edbaf25fc02581dc",
        "row-digests.csv": "aebfb5a08d0756f39e14020cb9678d36b5ada391f52211713b297a75707e64b4",
        "workload.csv": "8acce04551960279b5f11fca416747d046e8c3ceeaff94df73b3e4c8bd8e07fb",
    }


def test_decomposition_v1_known_answer_remains_verifiable(tmp_path: Path) -> None:
    root = tmp_path / "bundle-v1"
    summary = generate_decomposition_bundle(root, version=1)

    assert (summary.row_count, summary.case_count, summary.omitted_cases) == (
        22_215,
        22_219,
        1_156,
    )
    assert (
        summary.manifest_sha256
        == "2ec9dc18bc6b8f58c108705e2ddc071246bff5d5f6b3c2f94084eeb913b26fc1"
    )
    assert summary.schema_id == "hsb-wbgt-decomposition-sweep-v1"
    assert verify_decomposition_bundle(root) == summary


def test_decomposition_design_covers_levels_and_valid_source_rows(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    generate_decomposition_bundle(root)
    design = json.loads((root / DESIGN_FILENAME).read_text())
    assert {
        factor: tuple(record["value"] for record in records)
        for factor, records in design["factors"].items()
    } == FACTORS
    with (root / DESIGN_CASES_FILENAME).open(encoding="ascii", newline="") as stream:
        cases = list(csv.DictReader(stream))
    assert {row["kind"] for row in cases} == {"baseline", "main", "interaction", "boundary"}
    assert len({row["anchor_id"] for row in cases}) == 5
    assert all(row["outcome_scope"] and row["mechanism"] for row in cases)
    declared = {
        (left, right, scope, mechanism) for left, right, scope, mechanism in INTERACTION_REGISTRY
    }
    generated = {
        (row["factor_a"], row["factor_b"], row["outcome_scope"], row["mechanism"])
        for row in cases
        if row["kind"] == "interaction"
    }
    assert generated == declared
    assert all(row["boundary_id"] for row in cases if row["kind"] == "boundary")
    with (root / WORKLOAD_FILENAME).open(encoding="ascii", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == len({row["row_id"] for row in rows})
    for row in rows:
        assert float(row["dew_point_c"]) <= float(row["air_temperature_c"])
        if float(row["solar_radiation_w_m2"]) == 0:
            assert float(row["direct_fraction"]) == 0


def test_decomposition_projection_applies_target_capabilities(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    source.write_text(
        "row_id,air_temperature_c,dew_point_c,wind_speed_m_s,solar_radiation_w_m2,"
        "timestamp_utc,longitude_deg_east,latitude_deg_north,pressure_hpa,direct_fraction\n"
        "wbgt-row-00000001,30,20,1,500,2024-03-20T12:00:00Z,0,0,700,0.5\n",
        encoding="ascii",
    )
    expected = {
        "heatstress": ("1010", "0.8"),
        "heatstress-r": ("700", "0.5"),
        "heatstress-jl": ("700", "0.8"),
        "liljegren-c": ("700", "0.8"),
        "thermofeel": ("700", "0.5"),
        "pywbgt": ("700", "0.8"),
    }
    for target, wanted in expected.items():
        output = tmp_path / f"{target}.csv"
        row_map = tmp_path / f"{target}-map.csv"
        projected = project_decomposition_workload(source, output, row_map, target)
        with output.open(encoding="ascii", newline="") as stream:
            row = next(csv.DictReader(stream))
        assert (row["pressure_hpa"], row["direct_fraction"]) == wanted
        assert projected.row_count == 1
        assert row_map.read_text(encoding="ascii").splitlines()[-1] == (
            "wbgt-row-00000001,wbgt-row-00000001"
        )


def test_decomposition_uses_single_shard_csv_campaign(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    generate_decomposition_bundle(root)
    profile, variant, bundle = wbgt_bundle(root)

    assert (profile, variant, bundle.accepted_rows) == (
        "decomposition-sweep",
        "decomposition",
        8_217,
    )
    assert set(bundle.artifacts) == {"data", "design", "design-cases", "row-digests"}
    adapter = adapter_for_manifest(root / MANIFEST_FILENAME)
    assert adapter is not None
    assert adapter.result_format == "csv"


def test_decomposition_verification_rejects_changed_artifact(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    generate_decomposition_bundle(root)
    with (root / WORKLOAD_FILENAME).open("ab") as stream:
        stream.write(b"changed\n")
    with pytest.raises(BundleError, match="artifact differs"):
        verify_decomposition_bundle(root)

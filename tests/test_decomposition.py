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
from heatstressbench.framework.records import canonical_json


def test_decomposition_bundle_known_answer(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    summary = generate_decomposition_bundle(root)

    assert summary.row_count == 8_217
    assert summary.case_count == 8_234
    assert summary.omitted_cases == 578
    assert (
        summary.manifest_sha256
        == "0f89f9c1ae9ab9f097466fa2a0be365973a36c7f03ab619e980b8d4166ddb8b4"
    )
    assert summary.schema_id == "hsb-wbgt-decomposition-sweep-v2"
    assert summary.recipe_id == "decomposition-sweep-v2"
    assert verify_decomposition_bundle(root) == summary
    manifest = json.loads((root / MANIFEST_FILENAME).read_text())
    assert manifest["artifacts"] == {
        "design-cases.csv": "7dce0ba6c5ac74c92651363bacb237c7c9520a7c11bad7e58100866c0803d6d2",
            "design.json": "a7bbff351e823ef6ca2e29736f5b1d9fbcd7f44d5d49b66683c61db026987e0a",
        "row-digests.csv": "aebfb5a08d0756f39e14020cb9678d36b5ada391f52211713b297a75707e64b4",
        "workload.csv": "8acce04551960279b5f11fca416747d046e8c3ceeaff94df73b3e4c8bd8e07fb",
    }


def test_decomposition_v1_contract_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    generate_decomposition_bundle(root)
    manifest_path = root / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_bytes())
    manifest["schema_id"] = "hsb-wbgt-decomposition-sweep-v1"
    manifest["recipe"] = "decomposition-sweep-v1"
    manifest_path.write_bytes(canonical_json(manifest))

    with pytest.raises(BundleError, match="identity is unsupported"):
        verify_decomposition_bundle(root)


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
        "argonne-liljegren-c": ("700", "0.8"),
        "thermofeel": ("700", "0.5"),
        "kwodzicki-pywbgt": ("700", "0.8"),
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


def test_decomposition_uses_single_shard_csv_run(tmp_path: Path) -> None:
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

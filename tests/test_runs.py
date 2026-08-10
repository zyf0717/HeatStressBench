from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from heatstressbench.app import runs
from heatstressbench.errors import RunError


def _result_bundle(root: Path, target: str, values: list[str]) -> Path:
    root.mkdir()
    lines = ["cycle_ordinal,row_id,row_ordinal,status,value_c\n"]
    for ordinal, value in enumerate(values, 1):
        lines.append(f"1,row-{ordinal},{ordinal},ok,{value}\n")
    content = "".join(lines).encode()
    (root / "results.csv").write_bytes(content)
    (root / "result-manifest.json").write_text(
        json.dumps(
            {
                "result_rows": len(values),
                "results_sha256": hashlib.sha256(content).hexdigest(),
                "target_id": target,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return root


def test_numeric_workflow_and_direct_report(tmp_path: Path) -> None:
    definition = {
        "format_version": 1,
        "id": "test",
        "inputs": ["left", "right"],
        "targets": ["heatstress", "heatstress-r"],
        "workflow": "numeric-comparison",
    }
    workspace = tmp_path / "run"
    state = runs.start(
        definition,
        {
            "left": _result_bundle(tmp_path / "left", "heatstress", ["30", "31"]),
            "right": _result_bundle(tmp_path / "right", "heatstress-r", ["29", "33"]),
        },
        workspace,
    )
    assert state["status"] == "succeeded"
    result = json.loads((workspace / "artifacts/result.json").read_text())
    assert result["exploratory"] is True
    assert result["summary"]["maximum_absolute_difference_c"] == "2"
    report = tmp_path / "report.md"
    runs.report(workspace, report)
    assert "exploratory" in report.read_text().lower()


def test_performance_workflow_uses_balanced_cyclic_schedule(tmp_path: Path) -> None:
    measurements = {
        "targets": ["a", "b", "c"],
        "rounds": 3,
        "observations": [
            {"target": target, "duration_ns": index + 1}
            for index, target in enumerate(("a", "b", "c", "b", "c", "a", "c", "a", "b"))
        ],
    }
    path = tmp_path / "measurements.json"
    path.write_text(json.dumps(measurements), encoding="utf-8")
    state = runs.start(
        {"format_version": 1, "id": "perf", "inputs": ["measurements"], "workflow": "performance"},
        {"measurements": path},
        tmp_path / "performance",
    )
    assert state["status"] == "succeeded"


def _realistic_definition() -> dict[str, object]:
    return {
        "format_version": 1,
        "id": "realistic",
        "inputs": ["dataset", "left", "right"],
        "targets": ["heatstress", "heatstress-r"],
        "workflow": "realistic-comparison",
    }


def _realistic_inputs(tmp_path: Path, dataset: Path) -> dict[str, Path]:
    return {
        "dataset": dataset,
        "left": _result_bundle(tmp_path / "real-left", "heatstress", ["30"]),
        "right": _result_bundle(tmp_path / "real-right", "heatstress-r", ["31"]),
    }


def _assert_all_realistic_projections(result: dict[str, object], profile: str) -> None:
    harmonization = result["harmonization"]
    assert isinstance(harmonization, dict)
    assert harmonization["profile"] == profile
    assert harmonization["cohorts"]
    assert set(harmonization["projections"]) == {
        "heatstress",
        "heatstress-jl",
        "heatstress-r",
        "liljegren-c",
        "pywbgt",
        "thermofeel",
    }


def test_realistic_workflow_projects_nasa_manifest_workload(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "manifest.json").write_text(
        json.dumps(
            {
                "artifacts": {"workload": {"path": "workload.csv"}},
                "schema": {"id": "hsb-wbgt-realistic-input-v1"},
            }
        ),
        encoding="ascii",
    )
    (dataset / "workload.csv").write_text(
        "row_id,location_id,window_id,interval_start_utc,solar_geometry_time_utc,"
        "longitude_deg_east,latitude_deg_north,air_temperature_c,dew_point_c,"
        "source_relative_humidity_pct,derived_relative_humidity_pct,"
        "wind_speed_10m_m_s,pressure_hpa,ghi_w_m2,dhi_w_m2,"
        "direct_horizontal_w_m2,normalized_dhi_w_m2,direct_fraction\n"
        "source-1,singapore,march,2025-03-15T00:00:00Z,2025-03-15T00:30:00Z,"
        "103.8,1.3,30,25,70,70,2,1005,800,200,600,200,0.75\n",
        encoding="ascii",
    )
    workspace = tmp_path / "realistic"
    runs.start(_realistic_definition(), _realistic_inputs(tmp_path, dataset), workspace)
    result = json.loads((workspace / "artifacts/result.json").read_text())
    _assert_all_realistic_projections(result, "nasa-power")


def test_realistic_workflow_projects_era5_manifest_data(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "manifest.json").write_text(
        json.dumps(
            {
                "artifacts": [{"path": "data.csv", "role": "data"}],
                "schema_id": "hsb-wbgt-era5-land-hourly-v1",
            }
        ),
        encoding="ascii",
    )
    (dataset / "data.csv").write_text(
        "row_id,region_id,grid_cell_id,interval_start_utc,interval_end_utc,"
        "solar_geometry_time_utc,longitude_deg_east,latitude_deg_north,"
        "air_temperature_c,dew_point_c,wind_speed_10m_m_s,pressure_hpa,"
        "ghi_w_m2,direct_horizontal_w_m2,normalized_dhi_w_m2,direct_fraction\n"
        "source-1,singapore-coastal,latp013000-lonp1038000,2025-12-15T00:00:00Z,"
        "2025-12-15T01:00:00Z,2025-12-15T00:30:00Z,103.8,1.3,30,25,2,1005,"
        "800,600,200,0.75\n",
        encoding="ascii",
    )
    workspace = tmp_path / "realistic"
    runs.start(_realistic_definition(), _realistic_inputs(tmp_path, dataset), workspace)
    result = json.loads((workspace / "artifacts/result.json").read_text())
    _assert_all_realistic_projections(result, "era5")


@pytest.mark.parametrize(
    ("manifest", "error"),
    [
        ({"schema_id": "unknown"}, "schema is unsupported"),
        (
            {"artifacts": [], "schema_id": "hsb-wbgt-era5-land-hourly-v1"},
            "exactly one data artifact",
        ),
        (
            {
                "artifacts": [
                    {"path": "first.csv", "role": "data"},
                    {"path": "second.csv", "role": "data"},
                ],
                "schema_id": "hsb-wbgt-era5-land-hourly-v1",
            },
            "exactly one data artifact",
        ),
        (
            {
                "artifacts": {"workload": {}},
                "schema": {"id": "hsb-wbgt-realistic-input-v1"},
            },
            "declaration is malformed",
        ),
        (
            {
                "artifacts": {"workload": {"path": "../workload.csv"}},
                "schema": {"id": "hsb-wbgt-realistic-input-v1"},
            },
            "path is unsafe",
        ),
        (
            {
                "artifacts": {"workload": {"path": "missing.csv"}},
                "schema": {"id": "hsb-wbgt-realistic-input-v1"},
            },
            "artifact is unavailable",
        ),
    ],
)
def test_realistic_workflow_rejects_invalid_manifest_artifacts(
    tmp_path: Path, manifest: dict[str, object], error: str
) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")
    with pytest.raises(RunError, match=error):
        runs.start(_realistic_definition(), _realistic_inputs(tmp_path, dataset), tmp_path / "run")


def test_realistic_workflow_rejects_artifact_symlink_escape(
    tmp_path: Path, symlink_or_skip
) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "manifest.json").write_text(
        json.dumps(
            {
                "artifacts": {"workload": {"path": "workload.csv"}},
                "schema": {"id": "hsb-wbgt-realistic-input-v1"},
            }
        ),
        encoding="ascii",
    )
    outside = tmp_path / "outside.csv"
    outside.write_text("outside\n", encoding="ascii")
    symlink_or_skip(dataset / "workload.csv", outside)
    with pytest.raises(RunError, match="path escapes its bundle"):
        runs.start(_realistic_definition(), _realistic_inputs(tmp_path, dataset), tmp_path / "run")

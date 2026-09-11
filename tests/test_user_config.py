from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from heatstressbench.app.cli import main
from heatstressbench.app.config import load_yaml, resolve_config, template_yaml
from heatstressbench.app.datasets.canonical import FIELDS
from heatstressbench.app.diagnostics import DiagnosticError
from heatstressbench.app.targets.versions import default_version


def _write_config(path: Path, content: str | None = None) -> Path:
    path.write_text(content if content is not None else template_yaml(), encoding="utf-8")
    return path


def _diagnostics(path: Path) -> tuple:
    with pytest.raises(DiagnosticError) as caught:
        resolve_config(load_yaml(path), check_environment=False)
    return caught.value.diagnostics


def test_generated_template_is_deterministic_and_resolves(tmp_path: Path) -> None:
    first = template_yaml()
    second = template_yaml()
    assert first == second
    assert "metric: wbgt" in first
    assert "version: f77a263" in first
    assert "version: cd672a8" in first

    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "run.yaml")), check_environment=False
    )
    assert resolved.metric == "wbgt"
    assert resolved.dataset.preset == "generator-n"
    assert resolved.purpose == "comparison"
    assert resolved.pairwise is True
    assert resolved.parquet.float_type == "float32"
    assert resolved.parquet.float_encoding == "byte_stream_split"
    assert [target.id for target in resolved.enabled_targets] == [
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "kwodzicki-pywbgt",
        "thermofeel",
        "kong-huber-pywbgt",
        "meteor",
        "heatstress",
        "heatstress-r",
        "heatstress-jl",
    ]
    assert all(
        value > 0
        for value in (
            resolved.scheduler.workers,
            resolved.scheduler.materializers,
        )
    )


@pytest.mark.parametrize("version", ("5.0", "6.0", "7.0", "8.0", "8.1"))
def test_only_current_contract_is_accepted(tmp_path: Path, version: str) -> None:
    obsolete = template_yaml().replace('schema_version: "9.0"', f'schema_version: "{version}"')
    diagnostics = _diagnostics(_write_config(tmp_path / "obsolete.yaml", obsolete))
    assert any(item.code == "CONFIG_SCHEMA" for item in diagnostics)


def test_init_writes_deterministic_valid_template(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    assert main(["init", str(first)]) == 0
    capsys.readouterr()
    assert main(["init", str(second), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "9.0"
    assert first.read_bytes() == second.read_bytes()
    resolve_config(load_yaml(first), check_environment=False)


def test_generated_output_root_is_config_relative(tmp_path: Path) -> None:
    config = _write_config(tmp_path / "run.yaml")

    resolved = resolve_config(load_yaml(config), check_environment=False)

    assert "  output_root: .hsb/runs\n" in config.read_text(encoding="utf-8")
    assert resolved.output_root == tmp_path / ".hsb" / "runs"


def test_validate_json_reports_resolved_values(tmp_path: Path, capsys, monkeypatch) -> None:
    path = _write_config(tmp_path / "run.yaml")
    monkeypatch.setattr("heatstressbench.app.config.resolve.os.cpu_count", lambda: 7)
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )
    assert main(["validate", str(path), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["valid"] is True
    assert result["operation"] == "liljegren-outdoor-wbgt-v1"
    assert result["run"]["workers"] == 7
    assert result["run"]["parquet"] == {
        "float_encoding": "byte_stream_split",
        "float_type": "float32",
    }
    assert [target["id"] for target in result["targets"]] == [
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "kwodzicki-pywbgt",
        "thermofeel",
        "kong-huber-pywbgt",
        "meteor",
        "heatstress",
        "heatstress-r",
        "heatstress-jl",
    ]
    terrain = {
        target["id"]: target["wind_terrain"]
        for target in result["targets"]
        if target["wind_terrain"] is not None
    }
    assert terrain == {
        "argonne-liljegren-c": "urban",
        "heatstress-jl": "urban",
        "kwodzicki-pywbgt": "urban",
        "mdljts-wbgt": "urban",
    }


def test_selectable_wind_terrain_defaults_and_validates_per_target(tmp_path: Path) -> None:
    generated = template_yaml()
    assert generated.count("    wind_terrain: urban\n") == 4

    omitted = generated.replace("    wind_terrain: urban\n", "")
    diagnostics = _diagnostics(_write_config(tmp_path / "non-era5-default.yaml", omitted))
    assert sum(item.field.endswith(".wind_terrain") for item in diagnostics if item.field) == 4
    omitted = omitted.replace(
        "preset: generator-n", "preset: era5-global\n  date_from: 2025-01-01\n  date_to: 2025-01-01"
    )
    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "default.yaml", omitted)), check_environment=False
    )
    assert {
        target.id: target.wind_terrain
        for target in resolved.targets
        if target.wind_terrain is not None
    } == {
        "argonne-liljegren-c": "auto",
        "heatstress-jl": "auto",
        "kwodzicki-pywbgt": "auto",
        "mdljts-wbgt": "auto",
    }

    rural = generated.replace("    wind_terrain: urban", "    wind_terrain: rural", 1)
    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "rural.yaml", rural)), check_environment=False
    )
    assert resolved.targets[0].id == "argonne-liljegren-c"
    assert resolved.targets[0].wind_terrain == "rural"

    invalid = generated.replace("    wind_terrain: urban", "    wind_terrain: [urban]", 1)
    diagnostics = _diagnostics(_write_config(tmp_path / "invalid-terrain.yaml", invalid))
    assert any(
        item.code == "CONFIG_SCHEMA" and item.field == "targets[0].wind_terrain"
        for item in diagnostics
    )

    fixed = generated.replace(
        "  - id: thermofeel\n", "  - id: thermofeel\n    wind_terrain: urban\n"
    )
    diagnostics = _diagnostics(_write_config(tmp_path / "fixed.yaml", fixed))
    assert any(
        item.code == "CONFIG_INCOMPATIBLE_FIELDS" and item.field == "targets[3].wind_terrain"
        for item in diagnostics
    )


def test_parquet_storage_overrides_resolve_independently(tmp_path: Path) -> None:
    content = template_yaml().replace("    float_type: float32", "    float_type: float64")
    content = content.replace("    float_encoding: byte_stream_split", "    float_encoding: plain")

    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "run.yaml", content)), check_environment=False
    )

    assert resolved.parquet.float_type == "float64"
    assert resolved.parquet.float_encoding == "plain"


@pytest.mark.parametrize(
    ("field", "value"),
    (("float_type", "float16"), ("float_encoding", "delta")),
)
def test_invalid_parquet_storage_override_is_rejected(
    tmp_path: Path, field: str, value: str
) -> None:
    content = template_yaml().replace(
        f"    {field}: {'float32' if field == 'float_type' else 'byte_stream_split'}",
        f"    {field}: {value}",
    )

    diagnostics = _diagnostics(_write_config(tmp_path / "invalid.yaml", content))

    assert any(item.field == f"run.parquet.{field}" for item in diagnostics)


def test_yaml_syntax_diagnostic_has_line_and_column(tmp_path: Path, capsys) -> None:
    path = _write_config(tmp_path / "run.yaml", 'schema_version: "3.0"\nrun:\n  workers: [\n')
    assert main(["validate", str(path), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    diagnostic = result["diagnostics"][0]
    assert diagnostic["code"] == "CONFIG_YAML_SYNTAX"
    assert diagnostic["line"] == 4
    assert diagnostic["column"] > 0


def test_unknown_field_has_source_location_and_suggestion(tmp_path: Path) -> None:
    content = template_yaml().replace("  workers: auto", "  workres: auto")
    diagnostic = _diagnostics(_write_config(tmp_path / "run.yaml", content))[0]
    assert diagnostic.code == "CONFIG_UNKNOWN_FIELD"
    assert diagnostic.field == "run.workres"
    assert diagnostic.line is not None
    assert diagnostic.hint == "Did you mean `workers`?"


def test_removed_verification_workers_field_is_rejected(tmp_path: Path) -> None:
    content = template_yaml().replace(
        "  materializers: auto", "  materializers: auto\n  verification_workers: 8"
    )

    diagnostic = _diagnostics(_write_config(tmp_path / "run.yaml", content))[0]

    assert diagnostic.code == "CONFIG_UNKNOWN_FIELD"
    assert diagnostic.field == "run.verification_workers"


def test_duplicate_yaml_field_is_rejected(tmp_path: Path) -> None:
    path = _write_config(tmp_path / "run.yaml", 'schema_version: "3.0"\nschema_version: "3.0"\n')
    with pytest.raises(DiagnosticError) as caught:
        load_yaml(path)
    assert caught.value.diagnostics[0].code == "CONFIG_SCHEMA"
    assert caught.value.diagnostics[0].line == 2


@pytest.mark.parametrize("version", ["2.0", "3.3", "4.1", "5.0", "5.1", 3, True])
def test_unsupported_schema_version(version: object, tmp_path: Path) -> None:
    content = template_yaml().replace(
        'schema_version: "9.0"', f"schema_version: {json.dumps(version)}"
    )
    diagnostics = _diagnostics(_write_config(tmp_path / "run.yaml", content))
    assert any(
        item.code == "CONFIG_SCHEMA" and "schema_version" in item.summary for item in diagnostics
    )


def test_unknown_target_and_wrong_version_are_actionable(tmp_path: Path) -> None:
    unknown = template_yaml().replace("id: heatstress\n", "id: heatstres\n", 1)
    diagnostic = next(
        item
        for item in _diagnostics(_write_config(tmp_path / "unknown.yaml", unknown))
        if item.code == "TARGET_UNKNOWN"
    )
    assert diagnostic.hint == "Did you mean `heatstress`?"

    untested = template_yaml().replace(
        f"version: {default_version('heatstress-jl')}", "version: 9.9.9"
    )
    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "untested.yaml", untested)),
        check_environment=False,
    )
    diagnostic = next(item for item in resolved.warnings if item.code == "TARGET_VERSION_UNTESTED")
    assert diagnostic.target == "heatstress-jl"
    assert "attempt" in (diagnostic.detail or "")


def test_validate_json_warns_and_accepts_unlisted_package_version(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    content = template_yaml().replace("version: 0.4-5", "version: 0.4-6")
    path = _write_config(tmp_path / "untested.yaml", content)
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )

    assert main(["validate", str(path), "--json"]) == 0

    result = json.loads(capsys.readouterr().out)
    warning = next(
        item for item in result["diagnostics"] if item["code"] == "TARGET_VERSION_UNTESTED"
    )
    assert warning["severity"] == "warning"
    assert warning["target"] == "meteor"
    meteor = next(target for target in result["targets"] if target["id"] == "meteor")
    assert meteor["requested_version"] == "0.4-6"
    assert meteor["version_support"] == "untested-version"


def test_purpose_incompatible_fields_are_rejected(tmp_path: Path) -> None:
    content = template_yaml().replace("purpose: comparison", "purpose: performance")
    diagnostics = _diagnostics(_write_config(tmp_path / "run.yaml", content))
    incompatible = [item for item in diagnostics if item.code == "CONFIG_INCOMPATIBLE_FIELDS"]
    assert {item.field for item in incompatible} >= {"run.cycles", "analysis.pairwise"}
    assert any(item.field == "performance" for item in diagnostics)


def test_performance_purpose_resolves_without_parallel_state_fields(tmp_path: Path) -> None:
    content = (
        template_yaml()
        .replace("  purpose: comparison", "  purpose: performance")
        .replace("  cycles: 1\n", "", 1)
        .replace("  pairwise: true", "  pairwise: false")
        + "performance:\n  rounds: 5\n  warmup_cycles: 0\n  cycles: 2\n  cpu: null\n"
    )
    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "performance.yaml", content)), check_environment=False
    )
    assert resolved.purpose == "performance"
    assert resolved.cycles == 2
    assert resolved.performance is not None
    assert resolved.performance.warmup_cycles == 0


def test_generic_benchmark_is_not_a_run_purpose(tmp_path: Path) -> None:
    content = template_yaml().replace("purpose: comparison", "purpose: benchmark")
    diagnostics = _diagnostics(_write_config(tmp_path / "run.yaml", content))

    purpose = next(item for item in diagnostics if item.field == "run.purpose")
    assert purpose.code == "CONFIG_SCHEMA"
    assert "comparison, decomposition, performance" in str(purpose.hint)


def test_netcdf_has_explicit_unsupported_diagnostic(tmp_path: Path) -> None:
    source = tmp_path / "input.nc"
    source.touch()
    content = template_yaml().replace(
        "dataset:\n  preset: generator-n",
        "dataset:\n  provider: netcdf\n  path: input.nc",
    )
    diagnostics = _diagnostics(_write_config(tmp_path / "run.yaml", content))
    diagnostic = next(item for item in diagnostics if item.code == "NETCDF_UNSUPPORTED")
    assert diagnostic.summary == (
        "NetCDF input is defined by schema version 1 but is not executable in this release."
    )


def test_era5_credentials_are_checked_before_acquisition(tmp_path: Path, monkeypatch) -> None:
    content = (
        template_yaml()
        .replace(
            "preset: generator-n",
            "preset: era5-global\n  date_from: 2025-01-01\n  date_to: 2025-01-31",
        )
        .replace("pairwise: true", "pairwise: false")
    )
    path = _write_config(tmp_path / "run.yaml", content)
    monkeypatch.delenv("ECMWF_DATASTORES_KEY", raising=False)
    monkeypatch.setenv("ECMWF_DATASTORES_RC_FILE", str(tmp_path / "missing-credentials"))
    monkeypatch.setattr(
        "heatstressbench.app.config.validation._missing_modules", lambda modules: []
    )
    monkeypatch.setattr(
        "heatstressbench.app.config.validation.subprocess.run",
        lambda *args, **kwargs: type(
            "Result", (), {"returncode": 0, "stdout": "linux\n", "stderr": ""}
        )(),
    )
    with pytest.raises(DiagnosticError) as caught:
        resolve_config(load_yaml(path))
    assert any(item.code == "CREDENTIALS_MISSING" for item in caught.value.diagnostics)


def test_missing_input_and_invalid_output_root_are_rejected(tmp_path: Path) -> None:
    output = tmp_path / "not-a-directory"
    output.write_text("owned", encoding="ascii")
    content = (
        template_yaml()
        .replace(
            "dataset:\n  preset: generator-n",
            "dataset:\n  provider: csv\n  path: missing.csv",
        )
        .replace("output_root: .hsb/runs", "output_root: not-a-directory")
    )
    diagnostics = _diagnostics(_write_config(tmp_path / "run.yaml", content))
    assert {item.code for item in diagnostics} >= {"DATASET_SOURCE_MISSING", "CONFIG_SCHEMA"}


def test_era5_preset_accepts_existing_source_and_date_window(tmp_path: Path) -> None:
    source = tmp_path / "era5-acquisition"
    source.mkdir()
    content = template_yaml().replace(
        "dataset:\n  preset: generator-n",
        "dataset:\n"
        "  preset: era5-global\n"
        "  path: era5-acquisition\n"
        "  date_from: 2025-01-01\n"
        "  date_to: 2025-01-07",
    )

    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "run.yaml", content)), check_environment=False
    )

    assert resolved.dataset.path == source
    assert resolved.dataset.date_from.isoformat() == "2025-01-01"  # type: ignore[union-attr]
    assert resolved.dataset.date_to.isoformat() == "2025-01-07"  # type: ignore[union-attr]


def test_validate_json_serializes_dataset_dates(tmp_path: Path, capsys, monkeypatch) -> None:
    source = tmp_path / "era5-acquisition"
    source.mkdir()
    content = template_yaml().replace(
        "dataset:\n  preset: generator-n",
        "dataset:\n"
        "  preset: era5-global\n"
        "  path: era5-acquisition\n"
        "  date_from: 2025-01-01\n"
        "  date_to: 2025-01-01",
    )
    path = _write_config(tmp_path / "run.yaml", content)
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )

    assert main(["validate", str(path), "--json"]) == 0

    dataset = json.loads(capsys.readouterr().out)["dataset"]
    assert dataset["date_from"] == "2025-01-01"
    assert dataset["date_to"] == "2025-01-01"


def test_csv_content_is_validated_and_resolved_before_execution(tmp_path: Path) -> None:
    source = tmp_path / "observations.csv"
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(FIELDS)
    writer.writerow(
        (
            "valid",
            "35",
            "25",
            "1",
            "800",
            "2026-08-09T12:00:00Z",
            "103.8",
            "1.3",
            "1013.25",
            "0.8",
        )
    )
    writer.writerow(
        (
            "rejected",
            "35",
            "25",
            "1",
            "800",
            "2026-08-09T12:00:00Z",
            "103.8",
            "100",
            "1013.25",
            "0.8",
        )
    )
    source.write_text(stream.getvalue(), encoding="utf-8")
    content = template_yaml().replace(
        "dataset:\n  preset: generator-n",
        "dataset:\n  provider: csv\n  path: observations.csv",
    )

    resolved = resolve_config(
        load_yaml(_write_config(tmp_path / "run.yaml", content)), check_environment=False
    )

    assert resolved.dataset.accepted_rows == 1
    assert resolved.dataset.rejected_rows == 1


def test_csv_header_diagnostic_recommends_explicit_mapping(tmp_path: Path) -> None:
    source = tmp_path / "observations.csv"
    source.write_text("row_id,temperature\nrow-1,35\n", encoding="utf-8")
    content = template_yaml().replace(
        "dataset:\n  preset: generator-n",
        "dataset:\n  provider: csv\n  path: observations.csv",
    )

    diagnostic = next(
        item
        for item in _diagnostics(_write_config(tmp_path / "run.yaml", content))
        if item.code == "CSV_HEADERS"
    )

    assert "Missing" in (diagnostic.detail or "")
    assert "dataset.mapping" in (diagnostic.hint or "")


def test_init_refuses_to_overwrite_existing_file(tmp_path: Path, capsys) -> None:
    path = _write_config(tmp_path / "run.yaml", "owned by user\n")
    assert main(["init", str(path)]) == 2
    assert "OUTPUT_EXISTS" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "owned by user\n"

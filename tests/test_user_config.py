from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from heatstressbench.app.cli import main
from heatstressbench.app.config import load_yaml, resolve_config, template_yaml
from heatstressbench.app.datasets.canonical import CANONICAL_UNITS, FIELDS
from heatstressbench.app.diagnostics import DiagnosticError
from heatstressbench.app.targets.versions import default_version


def _write_config(path: Path, content: str | None = None) -> Path:
    path.write_text(content if content is not None else template_yaml(), encoding="utf-8")
    return path


def _diagnostics(path: Path) -> tuple:
    with pytest.raises(DiagnosticError) as caught:
        resolve_config(load_yaml(path), check_environment=False)
    return caught.value.diagnostics


class _InteractiveInput(io.StringIO):
    def isatty(self) -> bool:
        return True


class _NonInteractiveInput(io.StringIO):
    def isatty(self) -> bool:
        return False


def _canonical_csv(path: Path) -> None:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(FIELDS)
    writer.writerow(
        (
            "row-1",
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
    path.write_text(stream.getvalue(), encoding="utf-8")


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
        "heatmetrics",
        "heatstress",
        "heatstress-jl",
        "heatstress-r",
        "kong-huber-pywbgt",
        "kwodzicki-pywbgt",
        "lwbgt",
        "mdljts-wbgt",
        "meteor",
        "thermofeel",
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
    options = ["--dataset", "generator-n", "--purpose", "comparison"]
    assert main(["init", str(first), *options]) == 0
    capsys.readouterr()
    assert main(["init", str(second), *options, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "9.0"
    assert result["dataset"] == "generator-n"
    assert result["purpose"] == "comparison"
    assert result["output_root"] == str(tmp_path / ".hsb" / "runs")
    assert first.read_bytes() == second.read_bytes()
    assert '  output_root: ".hsb/runs"\n' in first.read_text(encoding="utf-8")
    resolve_config(load_yaml(first), check_environment=False)


def test_init_interactive_defaults_show_options(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _InteractiveInput("\n\n\n\n")
    )

    assert main(["init"]) == 0

    captured = capsys.readouterr()
    assert "Configuration path" in captured.err
    assert "Run purpose:" in captured.err
    assert "1) comparison (default)" in captured.err
    assert "Dataset:" in captured.err
    assert "1) generator-n (default)" in captured.err
    assert "Run output root" in captured.err
    assert captured.err.index("Configuration path") < captured.err.index("Run purpose:")
    assert captured.err.index("Dataset:") < captured.err.index("Run output root")
    path = tmp_path / ".hsb" / "configs" / "run.yaml"
    resolved = resolve_config(load_yaml(path), check_environment=False)
    assert resolved.dataset.preset == "generator-n"
    assert resolved.purpose == "comparison"
    assert resolved.output_root == tmp_path / ".hsb" / "runs"
    assert '  output_root: "../runs"\n' in path.read_text(encoding="utf-8")


def test_init_noninteractive_uses_default_config_and_output_paths(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                "--dataset",
                "generator-n",
                "--purpose",
                "comparison",
                "--json",
            ]
        )
        == 0
    )

    result = json.loads(capsys.readouterr().out)
    config = tmp_path / ".hsb" / "configs" / "run.yaml"
    assert result["config"] == str(config)
    assert result["output_root"] == str(tmp_path / ".hsb" / "runs")
    resolved = resolve_config(load_yaml(config), check_environment=False)
    assert resolved.output_root == tmp_path / ".hsb" / "runs"


def test_init_explicit_paths_skip_path_prompts(tmp_path: Path, capsys, monkeypatch) -> None:
    config = tmp_path / "config.yaml"
    output_root = tmp_path / "custom-runs"
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _InteractiveInput("\n\n")
    )

    assert main(["init", str(config), "--output-root", str(output_root)]) == 0

    prompts = capsys.readouterr().err
    assert "Configuration path" not in prompts
    assert "Run output root" not in prompts
    assert resolve_config(load_yaml(config), check_environment=False).output_root == output_root


def test_init_noninteractive_requires_explicit_options(tmp_path: Path, capsys, monkeypatch) -> None:
    path = tmp_path / "run.yaml"
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert main(["init", str(path)]) == 2

    assert not path.exists()
    assert "--purpose" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "preset", "purpose", "terrain", "pairwise"),
    [
        (
            [
                "--dataset",
                "nasa-power",
                "--purpose",
                "comparison",
                "--from",
                "2025-01-01",
                "--to",
                "2025-01-31",
            ],
            "nasa-power",
            "comparison",
            "urban",
            True,
        ),
        (
            [
                "--dataset",
                "era5-global",
                "--purpose",
                "comparison",
                "--from",
                "2025-01-01",
                "--to",
                "2025-01-31",
            ],
            "era5-global",
            "comparison",
            "auto",
            False,
        ),
        (
            ["--dataset", "generator-n", "--purpose", "performance"],
            "generator-n",
            "performance",
            "urban",
            False,
        ),
        (
            ["--purpose", "decomposition"],
            "decomposition-sweep",
            "decomposition",
            "urban",
            True,
        ),
    ],
)
def test_init_noninteractive_provider_and_purpose_templates(
    tmp_path: Path,
    monkeypatch,
    arguments: list[str],
    preset: str,
    purpose: str,
    terrain: str,
    pairwise: bool,
) -> None:
    path = tmp_path / f"{preset}-{purpose}.yaml"
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert main(["init", str(path), *arguments]) == 0

    resolved = resolve_config(load_yaml(path), check_environment=False)
    assert resolved.dataset.preset == preset
    assert resolved.purpose == purpose
    assert {
        target.wind_terrain for target in resolved.targets if target.wind_terrain is not None
    } == {terrain}
    assert resolved.pairwise is pairwise
    if purpose == "performance":
        assert resolved.performance is not None
        assert (
            resolved.performance.rounds,
            resolved.performance.warmup_cycles,
            resolved.performance.cycles,
            resolved.performance.cpu,
        ) == (5, 1, 1, None)


@pytest.mark.parametrize(
    ("dataset", "purpose"),
    [
        ("generator-n", "comparison"),
        ("generator-n", "performance"),
        ("csv", "comparison"),
        ("csv", "performance"),
        ("nasa-power", "comparison"),
        ("nasa-power", "performance"),
        ("era5-global", "comparison"),
        ("era5-global", "performance"),
        ("decomposition-sweep", "decomposition"),
    ],
)
def test_init_supports_every_dataset_purpose_combination(
    tmp_path: Path, monkeypatch, dataset: str, purpose: str
) -> None:
    source = tmp_path / "observations.csv"
    _canonical_csv(source)
    config = tmp_path / f"{dataset}-{purpose}.yaml"
    arguments = ["--dataset", dataset, "--purpose", purpose]
    if dataset == "csv":
        arguments.extend(("--dataset-path", source.name))
    elif dataset in {"nasa-power", "era5-global"}:
        arguments.extend(("--from", "2025-01-01", "--to", "2025-01-31"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert main(["init", str(config), *arguments]) == 0

    resolved = resolve_config(load_yaml(config), check_environment=False)
    assert resolved.purpose == purpose
    assert resolved.pairwise is (purpose != "performance" and dataset != "era5-global")
    if dataset == "csv":
        assert resolved.dataset.provider == "csv"
    else:
        assert resolved.dataset.preset == dataset


def test_init_interactive_era5_automatic_source(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "era5.yaml"
    answers = "\n4\n\n2025-01-01\n2025-01-31\n\n"
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _InteractiveInput(answers)
    )

    assert main(["init", str(path)]) == 0

    resolved = resolve_config(load_yaml(path), check_environment=False)
    assert resolved.dataset.preset == "era5-global"
    assert resolved.dataset.path is None
    assert resolved.dataset.date_from.isoformat() == "2025-01-01"  # type: ignore[union-attr]
    assert resolved.dataset.date_to.isoformat() == "2025-01-31"  # type: ignore[union-attr]


def test_init_csv_path_and_mapping(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.csv"
    mapping = tmp_path / "mapping.json"
    config = tmp_path / "csv.yaml"
    _canonical_csv(source)
    mapping.write_text(
        json.dumps(
            {
                "columns": dict(zip(FIELDS, FIELDS, strict=True)),
                "constants": {},
                "format_version": 1,
                "units": CANONICAL_UNITS,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                str(config),
                "--dataset",
                "csv",
                "--purpose",
                "comparison",
                "--dataset-path",
                source.name,
                "--mapping",
                mapping.name,
            ]
        )
        == 0
    )

    resolved = resolve_config(load_yaml(config), check_environment=False)
    assert resolved.dataset.provider == "csv"
    assert resolved.dataset.path == source
    assert resolved.dataset.mapping == mapping


def test_init_rebases_relative_csv_paths_from_invocation_directory(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "source #1.csv"
    mapping = tmp_path / "mapping #1.json"
    config = tmp_path / ".hsb" / "configs" / "csv.yaml"
    _canonical_csv(source)
    mapping.write_text(
        json.dumps(
            {
                "columns": dict(zip(FIELDS, FIELDS, strict=True)),
                "constants": {},
                "format_version": 1,
                "units": CANONICAL_UNITS,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                ".hsb/configs/csv.yaml",
                "--dataset",
                "csv",
                "--purpose",
                "comparison",
                "--dataset-path",
                source.name,
                "--mapping",
                mapping.name,
            ]
        )
        == 0
    )

    content = config.read_text(encoding="utf-8")
    assert '  path: "../../source #1.csv"' in content
    assert '  mapping: "../../mapping #1.json"' in content
    resolved = resolve_config(load_yaml(config), check_environment=False)
    assert resolved.dataset.path == source
    assert resolved.dataset.mapping == mapping
    assert resolved.output_root == tmp_path / ".hsb" / "runs"


def test_init_rebases_existing_remote_acquisition(tmp_path: Path, monkeypatch) -> None:
    acquisition = tmp_path / ".hsb" / "acquired" / "era5-global" / "2025-01"
    acquisition.mkdir(parents=True)
    config = tmp_path / ".hsb" / "configs" / "era5.yaml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                ".hsb/configs/era5.yaml",
                "--dataset",
                "era5-global",
                "--purpose",
                "comparison",
                "--dataset-path",
                ".hsb/acquired/era5-global/2025-01",
            ]
        )
        == 0
    )

    assert '  path: "../acquired/era5-global/2025-01"' in config.read_text(encoding="utf-8")
    resolved = resolve_config(load_yaml(config), check_environment=False)
    assert resolved.dataset.path == acquisition


def test_init_preserves_absolute_paths_and_custom_output_root(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.csv"
    output_root = tmp_path / "external runs"
    config = tmp_path / "nested" / "csv.yaml"
    _canonical_csv(source)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                str(config),
                "--dataset",
                "csv",
                "--purpose",
                "comparison",
                "--dataset-path",
                str(source),
                "--output-root",
                str(output_root),
            ]
        )
        == 0
    )

    content = config.read_text(encoding="utf-8")
    assert f"  path: {json.dumps(str(source))}" in content
    assert f"  output_root: {json.dumps(str(output_root))}" in content
    resolved = resolve_config(load_yaml(config), check_environment=False)
    assert resolved.dataset.path == source
    assert resolved.output_root == output_root


def test_init_rebases_relative_custom_output_root(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "nested" / "configs" / "run.yaml"
    output_root = tmp_path / "artifacts" / "runs"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                "nested/configs/run.yaml",
                "--dataset",
                "generator-n",
                "--purpose",
                "comparison",
                "--output-root",
                "artifacts/runs",
            ]
        )
        == 0
    )

    assert '  output_root: "../../artifacts/runs"' in config.read_text(encoding="utf-8")
    assert resolve_config(load_yaml(config), check_environment=False).output_root == output_root


def test_init_falls_back_to_absolute_paths_when_relative_path_is_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / ".hsb" / "configs" / "run.yaml"
    output_root = tmp_path / ".hsb" / "runs"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.os.path.relpath",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("different drives")),
    )

    assert (
        main(
            [
                "init",
                ".hsb/configs/run.yaml",
                "--dataset",
                "generator-n",
                "--purpose",
                "comparison",
            ]
        )
        == 0
    )

    assert f"  output_root: {json.dumps(str(output_root))}" in config.read_text(encoding="utf-8")
    assert resolve_config(load_yaml(config), check_environment=False).output_root == output_root


@pytest.mark.parametrize(
    "arguments",
    [
        ["--dataset", "generator-n", "--purpose", "comparison", "--mapping", "map.json"],
        [
            "--dataset",
            "generator-n",
            "--purpose",
            "comparison",
            "--dataset-path",
            "source.csv",
        ],
        ["--dataset", "decomposition-sweep", "--purpose", "comparison"],
        [
            "--dataset",
            "era5-global",
            "--purpose",
            "comparison",
            "--from",
            "2025-02-01",
            "--to",
            "2025-01-01",
        ],
    ],
)
def test_init_rejects_incompatible_options(
    tmp_path: Path, capsys, monkeypatch, arguments: list[str]
) -> None:
    path = tmp_path / "invalid.yaml"
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert main(["init", str(path), *arguments]) == 2

    assert not path.exists()
    assert "INIT_INPUT" in capsys.readouterr().err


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
        "heatmetrics",
        "heatstress",
        "heatstress-jl",
        "heatstress-r",
        "kong-huber-pywbgt",
        "kwodzicki-pywbgt",
        "lwbgt",
        "mdljts-wbgt",
        "meteor",
        "thermofeel",
    ]
    terrain = {
        target["id"]: target["wind_terrain"]
        for target in result["targets"]
        if target["wind_terrain"] is not None
    }
    assert terrain == {
        "argonne-liljegren-c": "urban",
        "heatmetrics": "urban",
        "heatstress-jl": "urban",
        "kwodzicki-pywbgt": "urban",
        "lwbgt": "urban",
        "mdljts-wbgt": "urban",
    }


def test_selectable_wind_terrain_defaults_and_validates_per_target(tmp_path: Path) -> None:
    generated = template_yaml()
    assert generated.count("    wind_terrain: urban\n") == 6

    omitted = generated.replace("    wind_terrain: urban\n", "")
    diagnostics = _diagnostics(_write_config(tmp_path / "non-era5-default.yaml", omitted))
    assert sum(item.field.endswith(".wind_terrain") for item in diagnostics if item.field) == 6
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
        "heatmetrics": "auto",
        "heatstress-jl": "auto",
        "kwodzicki-pywbgt": "auto",
        "lwbgt": "auto",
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
        item.code == "CONFIG_INCOMPATIBLE_FIELDS" and item.field == "targets[10].wind_terrain"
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
        "NetCDF input is defined by schema version 1 but is not executable."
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


def test_init_declines_overwrite_before_remaining_prompts(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    path = tmp_path / ".hsb" / "configs" / "run.yaml"
    path.parent.mkdir(parents=True)
    _write_config(path, "owned by user\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _InteractiveInput("\n\n")
    )

    assert main(["init"]) == 2

    error = capsys.readouterr().err
    assert "Overwrite? [y/N]" in error
    assert error.index("Configuration path") < error.index("Overwrite? [y/N]")
    assert "OUTPUT_EXISTS" in error
    assert "Run purpose" not in error
    assert path.read_text(encoding="utf-8") == "owned by user\n"


def test_init_confirms_overwrite_before_remaining_prompts(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    path = _write_config(tmp_path / "run.yaml", "replace me\n")
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _InteractiveInput("y\n\n\n\n")
    )

    assert main(["init", str(path)]) == 0

    prompts = capsys.readouterr().err
    assert prompts.index("Overwrite? [y/N]") < prompts.index("Run purpose:")
    assert resolve_config(load_yaml(path), check_environment=False).purpose == "comparison"
    assert "replace me" not in path.read_text(encoding="utf-8")


def test_init_noninteractive_refuses_to_overwrite_existing_file(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    path = _write_config(tmp_path / "run.yaml", "owned by user\n")
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                str(path),
                "--dataset",
                "generator-n",
                "--purpose",
                "comparison",
            ]
        )
        == 2
    )

    error = capsys.readouterr().err
    assert "Overwrite?" not in error
    assert "OUTPUT_EXISTS" in error
    assert path.read_text(encoding="utf-8") == "owned by user\n"


def test_init_noninteractive_overwrites_with_explicit_flag(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    path = _write_config(tmp_path / "run.yaml", "replace me\n")
    monkeypatch.setattr(
        "heatstressbench.app.commands.configuration.sys.stdin", _NonInteractiveInput("")
    )

    assert (
        main(
            [
                "init",
                str(path),
                "--dataset",
                "generator-n",
                "--purpose",
                "comparison",
                "--overwrite",
            ]
        )
        == 0
    )

    assert "Overwrite?" not in capsys.readouterr().err
    assert resolve_config(load_yaml(path), check_environment=False).purpose == "comparison"
    assert "replace me" not in path.read_text(encoding="utf-8")

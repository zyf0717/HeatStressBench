"""Strict schema-v1 validation and catalog-backed configuration resolution."""

from __future__ import annotations

import difflib
import importlib.util
import os
import subprocess
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from heatstressbench.app.catalog import ids, load
from heatstressbench.app.config.model import (
    DatasetConfig,
    PerformanceConfig,
    ResolvedConfig,
    SchedulerConfig,
    TargetConfig,
)
from heatstressbench.app.config.yaml import LoadedYaml
from heatstressbench.app.datasets.csv import CsvInputError, CsvValidation, validate_csv
from heatstressbench.app.datasets.registry import provider_ids
from heatstressbench.app.diagnostics import Diagnostic, DiagnosticError, Severity
from heatstressbench.app.targets.registry import target_ids
from heatstressbench.app.targets.versions import default_version, resolve_version
from heatstressbench.errors import TargetError

_TOP_FIELDS = {"schema_version", "metric", "dataset", "targets", "run", "analysis", "performance"}
_DATASET_FIELDS = {"preset", "provider", "path", "mapping", "date_from", "date_to"}
_TARGET_FIELDS = {"id", "version", "supports", "enabled"}
_RUN_FIELDS = {
    "mode",
    "output_root",
    "cycles",
    "workers",
    "materializers",
    "verification_workers",
    "timeout",
}
_ANALYSIS_FIELDS = {"pairwise"}
_PERFORMANCE_FIELDS = {"rounds", "warmup_rounds", "cycles", "cpu"}
_PROVIDERS = set(provider_ids())
_EXTRA_MODULES = {
    "analysis": ("numpy", "pandas", "pyarrow", "tabulate"),
    "era5": ("ecmwf.datastores", "netCDF4", "numpy", "pyarrow"),
}


def _diagnostic(
    loaded: LoadedYaml,
    code: str,
    summary: str,
    *,
    field: str | None = None,
    detail: str | None = None,
    hint: str | None = None,
    target: str | None = None,
    severity: Severity = "error",
) -> Diagnostic:
    line, column = loaded.marks.get(field, (None, None))
    return Diagnostic(
        code,
        severity,
        summary,
        detail=detail,
        path=str(loaded.path),
        line=line,
        column=column,
        field=field,
        target=target,
        hint=hint,
    )


def _mapping(
    loaded: LoadedYaml,
    value: object,
    field: str,
    allowed: set[str],
    diagnostics: list[Diagnostic],
) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        diagnostics.append(
            _diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must be a mapping", field=field)
        )
        return None
    for key in value:
        key_path = f"{field}.{key}" if field else str(key)
        if not isinstance(key, str) or key not in allowed:
            suggestion = difflib.get_close_matches(str(key), sorted(allowed), n=1)
            hint = (
                f"Did you mean `{suggestion[0]}`?"
                if suggestion
                else f"Allowed fields: {', '.join(sorted(allowed))}."
            )
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_UNKNOWN_FIELD",
                    f"Unknown configuration field: {key_path}",
                    field=key_path,
                    hint=hint,
                )
            )
    return value


def _required(
    loaded: LoadedYaml,
    mapping: Mapping[str, Any],
    key: str,
    prefix: str,
    diagnostics: list[Diagnostic],
) -> object:
    if key not in mapping:
        field = f"{prefix}.{key}" if prefix else key
        diagnostics.append(
            _diagnostic(
                loaded, "CONFIG_SCHEMA", f"Required field is missing: {field}", field=prefix or None
            )
        )
        return None
    return mapping[key]


def _positive_integer(
    loaded: LoadedYaml,
    value: object,
    field: str,
    diagnostics: list[Diagnostic],
    *,
    allow_zero: bool = False,
) -> int | None:
    minimum = 0 if allow_zero else 1
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        description = "a non-negative integer" if allow_zero else "a positive integer"
        diagnostics.append(
            _diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must be {description}", field=field)
        )
        return None
    return value


def _auto_integer(
    loaded: LoadedYaml,
    value: object,
    field: str,
    diagnostics: list[Diagnostic],
    automatic: int,
) -> int:
    if value == "auto":
        return automatic
    parsed = _positive_integer(loaded, value, field, diagnostics)
    return parsed or automatic


def _target_catalog() -> dict[str, dict[str, Any]]:
    return {target_id: load("targets", target_id)[0] for target_id in target_ids()}


def _preset_catalog() -> dict[str, str]:
    result = {}
    for preset_id in ids("presets"):
        definition = load("presets", preset_id)[0]
        provider = definition.get("provider")
        if not isinstance(provider, str) or provider not in _PROVIDERS:
            raise ValueError(f"packaged dataset preset provider is invalid: {preset_id}")
        result[preset_id] = provider
    return result


def _metric_operations() -> tuple[str, ...]:
    metric, _, _ = load("metrics", "wbgt")
    operations = metric.get("operations")
    if (
        not isinstance(operations, list)
        or len(operations) != 1
        or not all(isinstance(operation, str) for operation in operations)
    ):
        raise ValueError("packaged WBGT metric operation is invalid")
    return tuple(operations)


def _target_supports(recipe: Mapping[str, Any], operations: tuple[str, ...]) -> tuple[str, ...]:
    interface = recipe.get("public_interface")
    operation = interface.get("operation") if isinstance(interface, Mapping) else None
    return ("wbgt",) if operation in operations else ()


def _validate_source_files(
    loaded: LoadedYaml,
    provider: str,
    source_path: Path | None,
    mapping_path: Path | None,
    diagnostics: list[Diagnostic],
) -> CsvValidation | None:
    if source_path is not None:
        valid_source = (
            source_path.is_file() if provider in {"csv", "netcdf"} else source_path.exists()
        )
        if not valid_source:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "DATASET_SOURCE_MISSING",
                    f"Dataset source is unavailable: {source_path}",
                    field="dataset.path",
                    hint="Correct the path and rerun `hsb validate`.",
                )
            )
    if mapping_path is not None and not mapping_path.is_file():
        diagnostics.append(
            _diagnostic(
                loaded,
                "DATASET_SOURCE_MISSING",
                f"Mapping file is unavailable: {mapping_path}",
                field="dataset.mapping",
                hint="Correct the path and rerun `hsb validate`.",
            )
        )
    if provider == "csv" and source_path is None:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                "dataset.path is required for provider: csv",
                field="dataset",
            )
        )
    if (
        provider == "csv"
        and source_path is not None
        and source_path.is_file()
        and (mapping_path is None or mapping_path.is_file())
    ):
        try:
            return validate_csv(source_path, mapping_path)
        except CsvInputError as error:
            hint = None
            if error.code == "CSV_HEADERS":
                hint = "Rename the columns to the canonical schema or supply dataset.mapping."
            diagnostics.append(
                _diagnostic(
                    loaded,
                    error.code,
                    error.summary,
                    field="dataset.mapping" if error.code == "CSV_MAPPING" else "dataset.path",
                    detail=error.detail,
                    hint=hint,
                )
            )
    return None


def _validate_output_root(
    loaded: LoadedYaml, output_root: Path, diagnostics: list[Diagnostic]
) -> None:
    if output_root.exists() and not output_root.is_dir():
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"Run output root is not a directory: {output_root}",
                field="run.output_root",
                hint="Choose a directory for generated run bundles.",
            )
        )
        return
    parent = output_root
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"Nearest output-root parent is not writable: {parent}",
                field="run.output_root",
                hint="Choose an output root below a writable directory.",
            )
        )


def _date_value(
    loaded: LoadedYaml,
    value: object,
    field: str,
    diagnostics: list[Diagnostic],
) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        diagnostics.append(
            _diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must be an ISO date", field=field)
        )
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"{field} must use YYYY-MM-DD",
                field=field,
            )
        )
        return None
    if value != parsed.isoformat():
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"{field} must use canonical YYYY-MM-DD",
                field=field,
            )
        )
        return None
    return parsed


def _missing_modules(modules: tuple[str, ...]) -> list[str]:
    missing = []
    for module in modules:
        try:
            found = importlib.util.find_spec(module) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            found = False
        if not found:
            missing.append(module)
    return missing


def _era5_credentials_available() -> bool:
    if os.environ.get("ECMWF_DATASTORES_KEY"):
        return True
    configured = os.environ.get("ECMWF_DATASTORES_RC_FILE")
    path = Path(configured).expanduser() if configured else Path.home() / ".ecmwfdatastoresrc"
    try:
        values = {
            key.strip(): value.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if ":" in line
            for key, value in [line.split(":", 1)]
        }
    except (OSError, UnicodeDecodeError):
        return False
    return bool(values.get("key"))


def _validate_environment(
    loaded: LoadedYaml,
    provider: str,
    pairwise: bool,
    source_path: Path | None,
    diagnostics: list[Diagnostic],
) -> None:
    required_extras = (["era5"] if provider == "era5" else []) + (["analysis"] if pairwise else [])
    for extra in required_extras:
        missing = _missing_modules(_EXTRA_MODULES[extra])
        if missing:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "DEPENDENCY_MISSING",
                    f"Required {extra} dependencies are missing",
                    detail=f"Missing modules: {', '.join(missing)}",
                    hint=f"Install them with `uv sync --extra {extra}`.",
                )
            )
    if provider == "era5" and source_path is None and not _era5_credentials_available():
        diagnostics.append(
            _diagnostic(
                loaded,
                "CREDENTIALS_MISSING",
                "Copernicus CDS credentials are missing",
                hint=(
                    "Configure `~/.ecmwfdatastoresrc` or set `ECMWF_DATASTORES_KEY` "
                    "before validating this ERA5 run."
                ),
            )
        )
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Os}}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as error:
        diagnostics.append(
            _diagnostic(
                loaded,
                "DOCKER_UNAVAILABLE",
                "Docker daemon is unavailable",
                detail=str(error),
                hint="Install Docker and start a Linux container daemon.",
            )
        )
    else:
        if result.returncode or result.stdout.strip().lower() != "linux":
            detail = (
                result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            )
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "DOCKER_UNAVAILABLE",
                    "A Linux Docker daemon is required",
                    detail=detail,
                    hint="Install Docker and start a Linux container daemon.",
                )
            )


def resolve_config(loaded: LoadedYaml, *, check_environment: bool = True) -> ResolvedConfig:
    diagnostics: list[Diagnostic] = []
    metric_operations = _metric_operations()
    presets = _preset_catalog()
    root = _mapping(loaded, loaded.value, "", _TOP_FIELDS, diagnostics)
    if root is None:
        raise DiagnosticError(diagnostics)

    schema_version = _required(loaded, root, "schema_version", "", diagnostics)
    if isinstance(schema_version, bool) or schema_version != 1:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"Unsupported schema_version: {schema_version!r}",
                field="schema_version",
                hint="Set `schema_version: 1`.",
            )
        )

    metric = _required(loaded, root, "metric", "", diagnostics)
    if metric != "wbgt":
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"Unsupported metric: {metric!r}",
                field="metric",
                hint="This release executes only `wbgt`.",
            )
        )

    dataset_raw = _mapping(
        loaded,
        _required(loaded, root, "dataset", "", diagnostics),
        "dataset",
        _DATASET_FIELDS,
        diagnostics,
    )
    provider = "generated"
    preset: str | None = None
    source_path: Path | None = None
    mapping_path: Path | None = None
    date_from: date | None = None
    date_to: date | None = None
    csv_validation: CsvValidation | None = None
    if dataset_raw is not None:
        has_preset = "preset" in dataset_raw
        has_provider = "provider" in dataset_raw
        if has_preset == has_provider:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_INCOMPATIBLE_FIELDS",
                    "dataset must define exactly one of preset or provider",
                    field="dataset",
                )
            )
        if has_preset:
            candidate = dataset_raw.get("preset")
            if not isinstance(candidate, str) or candidate not in presets:
                suggestion = difflib.get_close_matches(str(candidate), sorted(presets), n=1)
                hint = (
                    f"Did you mean `{suggestion[0]}`?"
                    if suggestion
                    else f"Available presets: {', '.join(sorted(presets))}."
                )
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_SCHEMA",
                        f"Unknown dataset preset: {candidate!r}",
                        field="dataset.preset",
                        hint=hint,
                    )
                )
            else:
                preset = candidate
                provider = presets[candidate]
        elif has_provider:
            candidate = dataset_raw.get("provider")
            if not isinstance(candidate, str) or candidate not in _PROVIDERS:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_SCHEMA",
                        f"Unknown dataset provider: {candidate!r}",
                        field="dataset.provider",
                        hint=f"Available providers: {', '.join(sorted(_PROVIDERS))}.",
                    )
                )
            else:
                provider = candidate

        for key in ("path", "mapping"):
            value = dataset_raw.get(key)
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_SCHEMA",
                            f"dataset.{key} must be a non-empty path",
                            field=f"dataset.{key}",
                        )
                    )
                else:
                    resolved = (loaded.path.parent / value).resolve()
                    if key == "path":
                        source_path = resolved
                    else:
                        mapping_path = resolved

        if has_preset:
            if mapping_path is not None:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "dataset.mapping cannot be combined with a preset",
                        field="dataset.mapping",
                    )
                )
            if source_path is not None and provider not in {"era5", "nasa-power"}:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        f"Preset {preset!r} does not accept an existing source path",
                        field="dataset.path",
                    )
                )
        elif has_provider:
            if provider != "csv" and mapping_path is not None:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "dataset.mapping is supported only by provider: csv",
                        field="dataset.mapping",
                    )
                )
            if provider not in {"csv", "netcdf"}:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        f"Provider {provider!r} requires a packaged preset in schema version 1",
                        field="dataset.provider",
                        hint="Select the corresponding dataset.preset and optionally add dataset.path.",
                    )
                )
            if provider == "netcdf":
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "NETCDF_UNSUPPORTED",
                        "NetCDF input is defined by schema version 1 but is not executable in this release.",
                        field="dataset.provider",
                    )
                )

        has_date_from = "date_from" in dataset_raw
        has_date_to = "date_to" in dataset_raw
        if has_date_from != has_date_to:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_INCOMPATIBLE_FIELDS",
                    "dataset.date_from and dataset.date_to must be specified together",
                    field="dataset",
                )
            )
        elif has_date_from:
            date_from = _date_value(
                loaded, dataset_raw.get("date_from"), "dataset.date_from", diagnostics
            )
            date_to = _date_value(
                loaded, dataset_raw.get("date_to"), "dataset.date_to", diagnostics
            )
            if provider != "era5":
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "Dataset date selection is supported only for ERA5",
                        field="dataset",
                    )
                )
            elif date_from is not None and date_to is not None and date_from > date_to:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "dataset.date_from must not be after dataset.date_to",
                        field="dataset.date_from",
                    )
                )
        csv_validation = _validate_source_files(
            loaded, provider, source_path, mapping_path, diagnostics
        )

    catalog = _target_catalog()
    run_value = root.get("run")
    requested_mode = (
        str(run_value.get("mode"))
        if isinstance(run_value, Mapping) and run_value.get("mode") in {"comparison", "performance"}
        else "comparison"
    )
    targets_raw = _required(loaded, root, "targets", "", diagnostics)
    resolved_targets: list[TargetConfig] = []
    seen_targets: set[str] = set()
    if not isinstance(targets_raw, list) or not targets_raw:
        diagnostics.append(
            _diagnostic(
                loaded, "CONFIG_SCHEMA", "targets must be a non-empty list", field="targets"
            )
        )
    else:
        for index, item in enumerate(targets_raw):
            prefix = f"targets[{index}]"
            target_raw = _mapping(loaded, item, prefix, _TARGET_FIELDS, diagnostics)
            if target_raw is None:
                continue
            target_id = _required(loaded, target_raw, "id", prefix, diagnostics)
            version = _required(loaded, target_raw, "version", prefix, diagnostics)
            supports = _required(loaded, target_raw, "supports", prefix, diagnostics)
            enabled = target_raw.get("enabled", True)
            if not isinstance(enabled, bool):
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_SCHEMA",
                        f"{prefix}.enabled must be a boolean",
                        field=f"{prefix}.enabled",
                    )
                )
                enabled = False
            if not isinstance(target_id, str) or target_id not in catalog:
                suggestion = difflib.get_close_matches(str(target_id), sorted(catalog), n=1)
                hint = (
                    f"Did you mean `{suggestion[0]}`?"
                    if suggestion
                    else f"Available targets: {', '.join(sorted(catalog))}."
                )
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "TARGET_UNKNOWN",
                        f"Unknown target: {target_id!r}",
                        field=f"{prefix}.id",
                        hint=hint,
                    )
                )
                continue
            if target_id in seen_targets:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_SCHEMA",
                        f"Target is listed more than once: {target_id}",
                        field=f"{prefix}.id",
                        target=target_id,
                    )
                )
                continue
            seen_targets.add(target_id)
            recipe = catalog[target_id]
            catalog_supports = _target_supports(recipe, metric_operations)
            resolved_version = None
            if isinstance(version, str):
                try:
                    resolved_version = resolve_version(
                        target_id,
                        version,
                        provider=provider,
                        mode=requested_mode,
                        preset=preset,
                    )
                except TargetError:
                    resolved_version = None
            if resolved_version is None:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "TARGET_VERSION",
                        f"Target version is not resolvable for {target_id}",
                        field=f"{prefix}.version",
                        detail=f"Requested: {version!r}; default: {default_version(target_id)!r}.",
                        hint="Use a valid ecosystem package version or a listed source revision.",
                        target=target_id,
                    )
                )
                resolved_selector = default_version(target_id)
                resolved_version = resolve_version(
                    target_id,
                    resolved_selector,
                    provider=provider,
                    mode=requested_mode,
                    preset=preset,
                )
            elif resolved_version.support != "tested":
                code = (
                    "TARGET_VERSION_UNTESTED"
                    if resolved_version.support == "untested-version"
                    else "TARGET_COMBINATION_UNTESTED"
                )
                summary = (
                    f"Target version has not been tested: {target_id} {version}"
                    if resolved_version.support == "untested-version"
                    else f"Target version is untested for this run: {target_id} {version}"
                )
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        code,
                        summary,
                        field=f"{prefix}.version",
                        detail=(
                            f"Dataset: {preset or provider}; mode: {requested_mode}. "
                            "The run will attempt this exact version."
                        ),
                        hint="If the verified run succeeds, HeatStressBench will generate a catalogue contribution candidate.",
                        target=target_id,
                        severity="warning",
                    )
                )
            if supports != list(catalog_supports):
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "TARGET_CONFIGURATION",
                        f"Target capability metadata differs for {target_id}",
                        field=f"{prefix}.supports",
                        detail=(
                            f"Expected: [{', '.join(catalog_supports)}]. "
                            "The supports field is catalog metadata, not an override."
                        ),
                        target=target_id,
                    )
                )
            if enabled and metric not in catalog_supports:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "TARGET_METRIC_UNSUPPORTED",
                        f"Target {target_id} does not support metric {metric!r}",
                        field="metric",
                        target=target_id,
                        hint="Supported metrics: wbgt.",
                    )
                )
            resolved_targets.append(
                TargetConfig(
                    target_id,
                    str(recipe.get("display_name", target_id)),
                    str(version),
                    resolved_version.resolved,
                    catalog_supports,
                    enabled,
                    resolved_version.support,
                    resolved_version.catalogue_sha256,
                    resolved_version.entry_sha256,
                )
            )
    if resolved_targets and not any(target.enabled for target in resolved_targets):
        diagnostics.append(
            _diagnostic(
                loaded, "CONFIG_SCHEMA", "At least one target must be enabled", field="targets"
            )
        )

    run_raw = _mapping(
        loaded, _required(loaded, root, "run", "", diagnostics), "run", _RUN_FIELDS, diagnostics
    )
    mode = "comparison"
    output_root = (loaded.path.parent / ".hsb/runs").resolve()
    timeout: int | None = None
    cpu_count = max(1, os.cpu_count() or 1)
    automatic_workers = min(
        cpu_count, max(1, len([target for target in resolved_targets if target.enabled]))
    )
    workers = automatic_workers
    materializers = min(2, automatic_workers)
    verification_workers = automatic_workers
    run_cycles = 1
    if run_raw is not None:
        mode_value = _required(loaded, run_raw, "mode", "run", diagnostics)
        if mode_value not in {"comparison", "performance"}:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_SCHEMA",
                    f"Unsupported run.mode: {mode_value!r}",
                    field="run.mode",
                    hint="Supported modes: comparison, performance.",
                )
            )
        else:
            mode = mode_value
        output_value = _required(loaded, run_raw, "output_root", "run", diagnostics)
        if not isinstance(output_value, str) or not output_value.strip():
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_SCHEMA",
                    "run.output_root must be a non-empty path",
                    field="run.output_root",
                )
            )
        else:
            output_root = (loaded.path.parent / output_value).resolve()
            _validate_output_root(loaded, output_root, diagnostics)
        workers = _auto_integer(
            loaded,
            run_raw.get("workers", "auto"),
            "run.workers",
            diagnostics,
            automatic_workers,
        )
        materializers = _auto_integer(
            loaded,
            run_raw.get("materializers", "auto"),
            "run.materializers",
            diagnostics,
            min(2, workers),
        )
        verification_workers = _auto_integer(
            loaded,
            run_raw.get("verification_workers", "auto"),
            "run.verification_workers",
            diagnostics,
            workers,
        )
        if "timeout" in run_raw and run_raw["timeout"] is not None:
            timeout = _positive_integer(loaded, run_raw["timeout"], "run.timeout", diagnostics)
        if "cycles" in run_raw:
            parsed_cycles = _positive_integer(loaded, run_raw["cycles"], "run.cycles", diagnostics)
            if parsed_cycles is not None:
                run_cycles = parsed_cycles
            if mode == "performance":
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "run.cycles is incompatible with performance mode; use performance.cycles",
                        field="run.cycles",
                    )
                )

    analysis_raw = _mapping(
        loaded, root.get("analysis", {}), "analysis", _ANALYSIS_FIELDS, diagnostics
    )
    pairwise = False
    if analysis_raw is not None:
        pairwise_value = analysis_raw.get("pairwise", False)
        if not isinstance(pairwise_value, bool):
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_SCHEMA",
                    "analysis.pairwise must be a boolean",
                    field="analysis.pairwise",
                )
            )
        else:
            pairwise = pairwise_value
        if mode == "performance" and pairwise:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_INCOMPATIBLE_FIELDS",
                    "Pairwise analysis is incompatible with performance mode",
                    field="analysis.pairwise",
                    hint="Set `analysis.pairwise: false`.",
                )
            )

    performance: PerformanceConfig | None = None
    performance_raw_value = root.get("performance")
    if mode == "comparison" and performance_raw_value is not None:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_INCOMPATIBLE_FIELDS",
                "performance fields require run.mode: performance",
                field="performance",
            )
        )
    elif mode == "performance":
        performance_raw = _mapping(
            loaded, performance_raw_value, "performance", _PERFORMANCE_FIELDS, diagnostics
        )
        if performance_raw is not None:
            rounds = (
                _positive_integer(
                    loaded, performance_raw.get("rounds", 5), "performance.rounds", diagnostics
                )
                or 5
            )
            warmups = _positive_integer(
                loaded,
                performance_raw.get("warmup_rounds", 1),
                "performance.warmup_rounds",
                diagnostics,
                allow_zero=True,
            )
            performance_cycles = (
                _positive_integer(
                    loaded, performance_raw.get("cycles", 1), "performance.cycles", diagnostics
                )
                or 1
            )
            cpu_value = performance_raw.get("cpu")
            cpu = (
                None
                if cpu_value is None
                else _positive_integer(
                    loaded, cpu_value, "performance.cpu", diagnostics, allow_zero=True
                )
            )
            performance = PerformanceConfig(
                rounds, warmups if warmups is not None else 1, performance_cycles, cpu
            )

    errors = [item for item in diagnostics if item.severity == "error"]
    if check_environment and not errors:
        _validate_environment(loaded, provider, pairwise, source_path, diagnostics)
    errors = [item for item in diagnostics if item.severity == "error"]
    if errors:
        raise DiagnosticError(diagnostics)
    return ResolvedConfig(
        1,
        "wbgt",
        metric_operations[0],
        DatasetConfig(
            provider,
            preset,
            source_path,
            mapping_path,
            date_from,
            date_to,
            len(csv_validation.accepted_rows) if csv_validation else None,
            len({item.source_line for item in csv_validation.rejections}) if csv_validation else 0,
            csv_validation.ignored_headers if csv_validation else (),
        ),
        tuple(resolved_targets),
        mode,  # type: ignore[arg-type]
        output_root,
        run_cycles if performance is None else performance.cycles,
        timeout,
        SchedulerConfig(workers, materializers, verification_workers),
        pairwise,
        performance,
        tuple(item for item in diagnostics if item.severity == "warning"),
    )


def template_yaml() -> str:
    catalog = _target_catalog()
    metric_operations = _metric_operations()
    target_lines = []
    for target_id in catalog:
        supports = ", ".join(_target_supports(catalog[target_id], metric_operations))
        target_lines.extend(
            (
                f"  - id: {target_id}",
                f"    version: {default_version(target_id)}",
                f"    supports: [{supports}]",
                "    enabled: true",
            )
        )
    return "\n".join(
        [
            "schema_version: 1",
            "",
            "metric: wbgt",
            "",
            "dataset:",
            "  preset: generator-n",
            "",
            "targets:",
            *target_lines,
            "",
            "run:",
            "  mode: comparison",
            "  output_root: .hsb/runs",
            "  cycles: 1",
            "  workers: auto",
            "  materializers: auto",
            "  verification_workers: auto",
            "",
            "analysis:",
            "  pairwise: true",
            "",
        ]
    )

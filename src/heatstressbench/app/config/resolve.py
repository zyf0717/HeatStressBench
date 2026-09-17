"""Strict run-contract validation and catalog-backed configuration resolution."""

from __future__ import annotations

import difflib
import json
import os
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

from heatstressbench.app.catalog import ids, load
from heatstressbench.app.config.model import (
    DatasetConfig,
    ParquetConfig,
    PerformanceConfig,
    ResolvedConfig,
    SchedulerConfig,
    TargetConfig,
)
from heatstressbench.app.config.validation import auto_integer as _auto_integer
from heatstressbench.app.config.validation import date_value as _date_value
from heatstressbench.app.config.validation import diagnostic as _diagnostic
from heatstressbench.app.config.validation import mapping as _mapping
from heatstressbench.app.config.validation import positive_integer as _positive_integer
from heatstressbench.app.config.validation import required as _required
from heatstressbench.app.config.validation import validate_environment as _validate_environment
from heatstressbench.app.config.validation import validate_output_root as _validate_output_root
from heatstressbench.app.config.validation import validate_source_files as _validate_source_files
from heatstressbench.app.config.yaml import LoadedYaml
from heatstressbench.app.datasets.csv import CsvValidation
from heatstressbench.app.datasets.registry import provider_ids
from heatstressbench.app.diagnostics import Diagnostic, DiagnosticError
from heatstressbench.app.manifests import RUN_CONTRACT_VERSION
from heatstressbench.app.targets.registry import target_ids
from heatstressbench.app.targets.versions import default_version, resolve_version
from heatstressbench.app.wind import (
    CONFIGURABLE_WIND_TARGETS,
    CONFIGURABLE_WIND_TERRAIN_TARGETS,
)
from heatstressbench.errors import BundleError, TargetError

_TOP_FIELDS = {"schema_version", "metric", "dataset", "targets", "run", "analysis", "performance"}
_DATASET_FIELDS = {"preset", "provider", "path", "mapping", "date_from", "date_to"}
_TARGET_FIELDS = {"id", "version", "supports", "enabled", "wind_height_m", "wind_terrain"}
_RUN_FIELDS = {
    "purpose",
    "output_root",
    "cycles",
    "workers",
    "materializers",
    "timeout",
    "parquet",
}
_PARQUET_FIELDS = {"float_type", "float_encoding"}
_ANALYSIS_FIELDS = {"pairwise"}
_PERFORMANCE_FIELDS = {"rounds", "warmup_cycles", "cycles", "cpu"}
_PROVIDERS = set(provider_ids())
INIT_DATASETS = ("generator-n", "decomposition-sweep", "csv", "nasa-power", "era5-global")
INIT_PURPOSES = ("comparison", "decomposition", "performance")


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


def resolve_config(loaded: LoadedYaml, *, check_environment: bool = True) -> ResolvedConfig:
    diagnostics: list[Diagnostic] = []
    metric_operations = _metric_operations()
    presets = _preset_catalog()
    root = _mapping(loaded, loaded.value, "", _TOP_FIELDS, diagnostics)
    if root is None:
        raise DiagnosticError(diagnostics)

    schema_version = _required(loaded, root, "schema_version", "", diagnostics)
    if schema_version != RUN_CONTRACT_VERSION:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"Unsupported schema_version: {schema_version!r}",
                field="schema_version",
                hint=f'Set `schema_version: "{RUN_CONTRACT_VERSION}"`.',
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
            if provider not in {"era5", "nasa-power"}:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "Dataset date selection is supported only for ERA5 and NASA POWER",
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
        if (
            preset in {"era5-global", "nasa-power"}
            and source_path is None
            and not (has_date_from and has_date_to)
        ):
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_REQUIRED",
                    "Automatic remote acquisition requires dataset.date_from and dataset.date_to",
                    field="dataset",
                )
            )
        csv_validation = _validate_source_files(
            loaded, provider, source_path, mapping_path, diagnostics
        )

    catalog = _target_catalog()
    run_value = root.get("run")
    requested_purpose = (
        str(run_value.get("purpose"))
        if isinstance(run_value, Mapping)
        and run_value.get("purpose") in {"comparison", "decomposition", "performance"}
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
            wind_height = target_raw.get("wind_height_m")
            if target_id in CONFIGURABLE_WIND_TARGETS:
                if "wind_height_m" not in target_raw:
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_REQUIRED",
                            f"{prefix}.wind_height_m is required",
                            field=prefix,
                            target=target_id,
                            hint="Set wind_height_m to 2 or 10.",
                        )
                    )
                if wind_height not in {2, 10} or isinstance(wind_height, bool):
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_SCHEMA",
                            f"{prefix}.wind_height_m must be 2 or 10",
                            field=f"{prefix}.wind_height_m",
                            target=target_id,
                        )
                    )
                    wind_height = 2
            else:
                if "wind_height_m" in target_raw:
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_INCOMPATIBLE_FIELDS",
                            f"{target_id} performs its own wind-height conversion",
                            field=f"{prefix}.wind_height_m",
                            target=target_id,
                            hint="Remove wind_height_m; this target must receive 10 m wind.",
                        )
                    )
                wind_height = 10
            wind_terrain = target_raw.get("wind_terrain", "auto")
            if target_id in CONFIGURABLE_WIND_TERRAIN_TARGETS:
                if not isinstance(wind_terrain, str) or wind_terrain not in (
                    "urban",
                    "rural",
                    "auto",
                ):
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_SCHEMA",
                            f"{prefix}.wind_terrain must be urban, rural, or auto",
                            field=f"{prefix}.wind_terrain",
                            target=target_id,
                        )
                    )
                    wind_terrain = "auto"
                if wind_terrain == "auto" and enabled and provider != "era5":
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_INCOMPATIBLE_FIELDS",
                            f"{prefix}.wind_terrain: auto requires ERA5",
                            field=f"{prefix}.wind_terrain",
                            target=target_id,
                            hint="Specify wind_terrain: urban or rural for this dataset.",
                        )
                    )
            else:
                if "wind_terrain" in target_raw:
                    diagnostics.append(
                        _diagnostic(
                            loaded,
                            "CONFIG_INCOMPATIBLE_FIELDS",
                            f"{target_id} does not expose a selectable wind terrain",
                            field=f"{prefix}.wind_terrain",
                            target=target_id,
                            hint="Remove wind_terrain; this target's wind treatment is fixed.",
                        )
                    )
                wind_terrain = None
            recipe = catalog[target_id]
            catalog_supports = _target_supports(recipe, metric_operations)
            resolved_version = None
            if isinstance(version, str):
                try:
                    resolved_version = resolve_version(
                        target_id,
                        version,
                        provider=provider,
                        purpose=requested_purpose,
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
                    purpose=requested_purpose,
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
                            f"Dataset: {preset or provider}; purpose: {requested_purpose}. "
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
                    int(wind_height),
                    wind_terrain,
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
    purpose = "comparison"
    output_root = (loaded.path.parent / ".hsb/runs").resolve()
    timeout: int | None = None
    cpu_count = max(1, os.cpu_count() or 1)
    automatic_workers = min(
        cpu_count, max(1, len([target for target in resolved_targets if target.enabled]))
    )
    workers = automatic_workers
    materializers = min(2, automatic_workers)
    run_cycles = 1
    parquet_float_type = "float32"
    parquet_float_encoding = "byte_stream_split"
    if run_raw is not None:
        purpose_value = _required(loaded, run_raw, "purpose", "run", diagnostics)
        if purpose_value not in {"comparison", "decomposition", "performance"}:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_SCHEMA",
                    f"Unsupported run.purpose: {purpose_value!r}",
                    field="run.purpose",
                    hint="Supported purposes: comparison, decomposition, performance.",
                )
            )
        else:
            purpose = purpose_value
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
        if "timeout" in run_raw and run_raw["timeout"] is not None:
            timeout = _positive_integer(loaded, run_raw["timeout"], "run.timeout", diagnostics)
        if "cycles" in run_raw:
            parsed_cycles = _positive_integer(loaded, run_raw["cycles"], "run.cycles", diagnostics)
            if parsed_cycles is not None:
                run_cycles = parsed_cycles
            if purpose == "performance":
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_INCOMPATIBLE_FIELDS",
                        "run.cycles is incompatible with performance purpose; use performance.cycles",
                        field="run.cycles",
                    )
                )
        parquet_raw = _mapping(
            loaded, run_raw.get("parquet", {}), "run.parquet", _PARQUET_FIELDS, diagnostics
        )
        if parquet_raw is not None:
            float_type = parquet_raw.get("float_type", parquet_float_type)
            if not isinstance(float_type, str) or float_type not in {"float32", "float64"}:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_SCHEMA",
                        f"Unsupported run.parquet.float_type: {float_type!r}",
                        field="run.parquet.float_type",
                        hint="Supported values: float32, float64.",
                    )
                )
            else:
                parquet_float_type = float_type
            float_encoding = parquet_raw.get("float_encoding", parquet_float_encoding)
            if not isinstance(float_encoding, str) or float_encoding not in {
                "byte_stream_split",
                "plain",
            }:
                diagnostics.append(
                    _diagnostic(
                        loaded,
                        "CONFIG_SCHEMA",
                        f"Unsupported run.parquet.float_encoding: {float_encoding!r}",
                        field="run.parquet.float_encoding",
                        hint="Supported values: byte_stream_split, plain.",
                    )
                )
            else:
                parquet_float_encoding = float_encoding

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
        if purpose == "performance" and pairwise:
            diagnostics.append(
                _diagnostic(
                    loaded,
                    "CONFIG_INCOMPATIBLE_FIELDS",
                    "Pairwise analysis is incompatible with performance purpose",
                    field="analysis.pairwise",
                    hint="Set `analysis.pairwise: false`.",
                )
            )

    performance: PerformanceConfig | None = None
    performance_raw_value = root.get("performance")
    if purpose != "performance" and performance_raw_value is not None:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_INCOMPATIBLE_FIELDS",
                "performance fields require run.purpose: performance",
                field="performance",
            )
        )
    elif purpose == "performance":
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
                performance_raw.get("warmup_cycles", 1),
                "performance.warmup_cycles",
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

    if purpose == "decomposition" and preset != "decomposition-sweep":
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_INCOMPATIBLE_FIELDS",
                "Decomposition purpose requires dataset.preset: decomposition-sweep",
                field="dataset.preset",
            )
        )
    if purpose != "decomposition" and preset == "decomposition-sweep":
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_INCOMPATIBLE_FIELDS",
                "The decomposition-sweep dataset requires run.purpose: decomposition",
                field="run.purpose",
            )
        )
    if purpose == "decomposition" and sum(target.enabled for target in resolved_targets) < 2:
        diagnostics.append(
            _diagnostic(
                loaded,
                "CONFIG_INCOMPATIBLE_FIELDS",
                "Decomposition comparison requires at least two enabled targets",
                field="targets",
            )
        )

    errors = [item for item in diagnostics if item.severity == "error"]
    if check_environment and not errors:
        _validate_environment(
            loaded,
            provider,
            pairwise or purpose == "decomposition",
            source_path,
            diagnostics,
        )
        if any(target.enabled and target.wind_terrain == "auto" for target in resolved_targets):
            from heatstressbench.app.data.era5.gurs import require_gdal

            try:
                require_gdal()
            except BundleError as error:
                diagnostics.append(
                    _diagnostic(loaded, "DEPENDENCY_MISSING", str(error), field="targets")
                )
    errors = [item for item in diagnostics if item.severity == "error"]
    if errors:
        raise DiagnosticError(diagnostics)
    return ResolvedConfig(
        RUN_CONTRACT_VERSION,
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
        purpose,  # type: ignore[arg-type]
        output_root,
        run_cycles if performance is None else performance.cycles,
        timeout,
        SchedulerConfig(workers, materializers),
        ParquetConfig(parquet_float_type, parquet_float_encoding),
        pairwise,
        performance,
        tuple(item for item in diagnostics if item.severity == "warning"),
    )


def template_yaml(
    *,
    dataset: str = "generator-n",
    purpose: str = "comparison",
    source_path: str | None = None,
    mapping_path: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    output_root: str | None = None,
) -> str:
    if dataset not in INIT_DATASETS:
        raise ValueError(f"unsupported initialization dataset: {dataset}")
    if purpose not in INIT_PURPOSES:
        raise ValueError(f"unsupported initialization purpose: {purpose}")
    if purpose == "decomposition" and dataset != "decomposition-sweep":
        raise ValueError("decomposition purpose requires dataset: decomposition-sweep")
    if purpose != "decomposition" and dataset == "decomposition-sweep":
        raise ValueError("dataset decomposition-sweep requires decomposition purpose")
    if dataset == "csv" and source_path is None:
        raise ValueError("CSV initialization requires a dataset path")
    if dataset not in {"csv", "nasa-power", "era5-global"} and source_path is not None:
        raise ValueError(f"dataset {dataset} does not accept a dataset path")
    if dataset != "csv" and mapping_path is not None:
        raise ValueError("a mapping path is supported only for CSV initialization")
    if (date_from is None) != (date_to is None):
        raise ValueError("initialization dates must be specified together")
    if date_from is not None and date_to is not None:
        if dataset not in {"nasa-power", "era5-global"}:
            raise ValueError("initialization dates are supported only for NASA POWER and ERA5")
        if date_from > date_to:
            raise ValueError("initialization start date must not be after the end date")
    if dataset in {"nasa-power", "era5-global"} and source_path is None and date_from is None:
        raise ValueError("remote initialization without a dataset path requires a date range")
    default_output_root = output_root is None
    output_root = ".hsb/runs" if output_root is None else output_root
    if not output_root.strip():
        raise ValueError("initialization output root must be a non-empty path")

    catalog = _target_catalog()
    metric_operations = _metric_operations()
    provider = "csv" if dataset == "csv" else _preset_catalog()[dataset]
    dataset_lines = [
        f"  {'provider' if dataset == 'csv' else 'preset'}: {dataset}",
        *(
            (f"  path: {json.dumps(source_path, ensure_ascii=False)}",)
            if source_path is not None
            else ()
        ),
        *(
            (f"  mapping: {json.dumps(mapping_path, ensure_ascii=False)}",)
            if mapping_path is not None
            else ()
        ),
        *((f"  date_from: {date_from.isoformat()}",) if date_from is not None else ()),
        *((f"  date_to: {date_to.isoformat()}",) if date_to is not None else ()),
    ]
    target_lines = []
    for target_id in catalog:
        supports = ", ".join(_target_supports(catalog[target_id], metric_operations))
        target_lines.extend(
            (
                f"  - id: {target_id}",
                f"    version: {default_version(target_id)}",
                f"    supports: [{supports}]",
                *(("    wind_height_m: 2",) if target_id in CONFIGURABLE_WIND_TARGETS else ()),
                *(
                    (f"    wind_terrain: {'auto' if provider == 'era5' else 'urban'}",)
                    if target_id in CONFIGURABLE_WIND_TERRAIN_TARGETS
                    else ()
                ),
                "    enabled: true",
            )
        )
    return "\n".join(
        [
            f'schema_version: "{RUN_CONTRACT_VERSION}"',
            "",
            "metric: wbgt",
            "",
            "dataset:",
            *dataset_lines,
            "",
            "targets:",
            *target_lines,
            "",
            "run:",
            f"  purpose: {purpose}",
            "  output_root: "
            + (output_root if default_output_root else json.dumps(output_root, ensure_ascii=False)),
            *(("  cycles: 1",) if purpose != "performance" else ()),
            "  workers: auto",
            "  materializers: auto",
            "  parquet:",
            "    float_type: float32",
            "    float_encoding: byte_stream_split",
            "",
            "analysis:",
            f"  pairwise: {'false' if purpose == 'performance' or provider == 'era5' else 'true'}",
            *(
                (
                    "",
                    "performance:",
                    "  rounds: 5",
                    "  warmup_cycles: 1",
                    "  cycles: 1",
                    "  cpu: null",
                )
                if purpose == "performance"
                else ()
            ),
            "",
        ]
    )

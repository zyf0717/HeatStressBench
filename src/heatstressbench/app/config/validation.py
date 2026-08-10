"""Reusable validation primitives for user run configuration."""

from __future__ import annotations

import difflib
import importlib.util
import os
import subprocess
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from heatstressbench.app.config.yaml import LoadedYaml
from heatstressbench.app.datasets.csv import CsvInputError, CsvValidation, validate_csv
from heatstressbench.app.diagnostics import Diagnostic, Severity

_EXTRA_MODULES = {
    "analysis": ("numpy", "pandas", "pyarrow", "tabulate"),
    "era5": ("ecmwf.datastores", "netCDF4", "numpy", "pyarrow"),
}


def diagnostic(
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


def mapping(
    loaded: LoadedYaml,
    value: object,
    field: str,
    allowed: set[str],
    diagnostics: list[Diagnostic],
) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        diagnostics.append(
            diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must be a mapping", field=field)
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
                diagnostic(
                    loaded,
                    "CONFIG_UNKNOWN_FIELD",
                    f"Unknown configuration field: {key_path}",
                    field=key_path,
                    hint=hint,
                )
            )
    return value


def required(
    loaded: LoadedYaml,
    value: Mapping[str, Any],
    key: str,
    prefix: str,
    diagnostics: list[Diagnostic],
) -> object:
    if key not in value:
        field = f"{prefix}.{key}" if prefix else key
        diagnostics.append(
            diagnostic(
                loaded, "CONFIG_SCHEMA", f"Required field is missing: {field}", field=prefix or None
            )
        )
        return None
    return value[key]


def positive_integer(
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
            diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must be {description}", field=field)
        )
        return None
    return value


def auto_integer(
    loaded: LoadedYaml,
    value: object,
    field: str,
    diagnostics: list[Diagnostic],
    automatic: int,
) -> int:
    if value == "auto":
        return automatic
    return positive_integer(loaded, value, field, diagnostics) or automatic


def validate_source_files(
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
                diagnostic(
                    loaded,
                    "DATASET_SOURCE_MISSING",
                    f"Dataset source is unavailable: {source_path}",
                    field="dataset.path",
                    hint="Correct the path and rerun `hsb validate`.",
                )
            )
    if mapping_path is not None and not mapping_path.is_file():
        diagnostics.append(
            diagnostic(
                loaded,
                "DATASET_SOURCE_MISSING",
                f"Mapping file is unavailable: {mapping_path}",
                field="dataset.mapping",
                hint="Correct the path and rerun `hsb validate`.",
            )
        )
    if provider == "csv" and source_path is None:
        diagnostics.append(
            diagnostic(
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
            hint = (
                "Rename the columns to the canonical schema or supply dataset.mapping."
                if error.code == "CSV_HEADERS"
                else None
            )
            diagnostics.append(
                diagnostic(
                    loaded,
                    error.code,
                    error.summary,
                    field="dataset.mapping" if error.code == "CSV_MAPPING" else "dataset.path",
                    detail=error.detail,
                    hint=hint,
                )
            )
    return None


def validate_output_root(
    loaded: LoadedYaml, output_root: Path, diagnostics: list[Diagnostic]
) -> None:
    if output_root.exists() and not output_root.is_dir():
        diagnostics.append(
            diagnostic(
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
            diagnostic(
                loaded,
                "CONFIG_SCHEMA",
                f"Nearest output-root parent is not writable: {parent}",
                field="run.output_root",
                hint="Choose an output root below a writable directory.",
            )
        )


def date_value(
    loaded: LoadedYaml,
    value: object,
    field: str,
    diagnostics: list[Diagnostic],
) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        diagnostics.append(
            diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must be an ISO date", field=field)
        )
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        diagnostics.append(
            diagnostic(loaded, "CONFIG_SCHEMA", f"{field} must use YYYY-MM-DD", field=field)
        )
        return None
    if value != parsed.isoformat():
        diagnostics.append(
            diagnostic(
                loaded, "CONFIG_SCHEMA", f"{field} must use canonical YYYY-MM-DD", field=field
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


def validate_environment(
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
                diagnostic(
                    loaded,
                    "DEPENDENCY_MISSING",
                    f"Required {extra} dependencies are missing",
                    detail=f"Missing modules: {', '.join(missing)}",
                    hint=f"Install them with `uv sync --extra {extra}`.",
                )
            )
    if provider == "era5" and source_path is None and not _era5_credentials_available():
        diagnostics.append(
            diagnostic(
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
            diagnostic(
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
                diagnostic(
                    loaded,
                    "DOCKER_UNAVAILABLE",
                    "A Linux Docker daemon is required",
                    detail=detail,
                    hint="Install Docker and start a Linux container daemon.",
                )
            )

"""Configuration and environment command handlers."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from heatstressbench import __version__
from heatstressbench.app import doctor
from heatstressbench.app.commands.common import emit
from heatstressbench.app.config import (
    INIT_DATASETS,
    INIT_PURPOSES,
    load_yaml,
    resolve_config,
    template_yaml,
)
from heatstressbench.app.diagnostics import Diagnostic, DiagnosticError, render_diagnostics
from heatstressbench.app.manifests import RUN_CONTRACT_VERSION


@dataclass(frozen=True, slots=True)
class InitSelection:
    dataset: str
    purpose: str
    source_path: str | None
    mapping_path: str | None
    date_from: date | None
    date_to: date | None
    output_root: str
    resolved_output_root: Path


def _init_error(summary: str, *, hint: str | None = None, field: str | None = None) -> None:
    raise DiagnosticError([Diagnostic("INIT_INPUT", "error", summary, field=field, hint=hint)])


def _read_prompt(prompt: str) -> str:
    print(prompt, end="", file=sys.stderr, flush=True)
    value = sys.stdin.readline()
    if value == "":
        _init_error(
            "Initialization input ended before configuration was complete",
            hint="Rerun interactively or provide all required `hsb init` flags.",
        )
    return value.strip()


def _prompt_choice(label: str, choices: tuple[str, ...], default: str) -> str:
    while True:
        print(f"{label}:", file=sys.stderr)
        for index, choice in enumerate(choices, start=1):
            suffix = " (default)" if choice == default else ""
            print(f"  {index}) {choice}{suffix}", file=sys.stderr)
        value = _read_prompt(f"Selection [{choices.index(default) + 1}]: ")
        if not value:
            return default
        if value.isdigit() and 1 <= int(value) <= len(choices):
            return choices[int(value) - 1]
        normalized = value.casefold()
        if normalized in choices:
            return normalized
        print(f"Choose 1-{len(choices)} or one of: {', '.join(choices)}.", file=sys.stderr)


def _prompt_text(label: str, *, optional: bool = False, default: str | None = None) -> str | None:
    while True:
        qualifier = f" [{default}]" if default is not None else " (optional)" if optional else ""
        value = _read_prompt(f"{label}{qualifier}: ")
        if not value and default is not None:
            return default
        if value or optional:
            return value or None
        print("A value is required.", file=sys.stderr)


def _prompt_yes_no(label: str, *, default: bool = False) -> bool:
    suffix = "Y/n" if default else "y/N"
    while True:
        value = _read_prompt(f"{label} [{suffix}]: ").casefold()
        if not value:
            return default
        if value in {"y", "yes"}:
            return True
        if value in {"n", "no"}:
            return False
        print("Enter yes or no.", file=sys.stderr)


def _required_noninteractive(field: str, flags: str) -> None:
    _init_error(
        f"{field} is required when initialization is non-interactive",
        field=field,
        hint=f"Provide {flags}, or rerun `hsb init` in an interactive terminal.",
    )


def _parse_init_date(value: str | None, option: str) -> date | None:
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        _init_error(f"{option} must use YYYY-MM-DD", field=option)
    if parsed.isoformat() != value:
        _init_error(f"{option} must use YYYY-MM-DD", field=option)
    return parsed


def _resolved_init_path(value: str, invocation_root: Path) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else invocation_root / path).resolve()


def _serialized_init_path(value: str, invocation_root: Path, config_path: Path) -> str:
    path = Path(value).expanduser()
    resolved = _resolved_init_path(value, invocation_root)
    if path.is_absolute():
        return str(resolved)
    try:
        relative = os.path.relpath(resolved, config_path.parent)
    except ValueError:
        return str(resolved)
    return Path(relative).as_posix()


def _init_selection(
    args: argparse.Namespace,
    *,
    config_path: Path,
    invocation_root: Path,
    guided: bool,
) -> InitSelection:
    interactive = sys.stdin.isatty()
    purpose = args.purpose
    if purpose is None:
        if not interactive:
            _required_noninteractive("purpose", "--purpose {comparison,decomposition,performance}")
        guided = True
        purpose = _prompt_choice(
            "Run purpose", ("comparison", "performance", "decomposition"), "comparison"
        )

    dataset = args.dataset
    if purpose == "decomposition":
        dataset = dataset or "decomposition-sweep"
        if dataset != "decomposition-sweep":
            _init_error(
                "Decomposition purpose requires dataset decomposition-sweep",
                field="dataset",
                hint="Remove --dataset or set `--dataset decomposition-sweep`.",
            )
    else:
        if dataset is None:
            if not interactive:
                _required_noninteractive(
                    "dataset",
                    "--dataset {generator-n,csv,nasa-power,era5-global}",
                )
            guided = True
            dataset = _prompt_choice(
                "Dataset",
                ("generator-n", "csv", "nasa-power", "era5-global"),
                "generator-n",
            )
        if dataset == "decomposition-sweep":
            _init_error(
                "Dataset decomposition-sweep requires decomposition purpose",
                field="dataset",
                hint="Set `--purpose decomposition`.",
            )

    source_path = args.dataset_path
    mapping_path = args.mapping
    date_from_value = args.date_from
    date_to_value = args.date_to

    if dataset == "csv":
        if source_path is None:
            if not interactive:
                _required_noninteractive("dataset path", "--dataset-path PATH")
            guided = True
            source_path = _prompt_text("CSV path (relative to the invocation directory)")
        if guided and mapping_path is None and _prompt_yes_no("Use a CSV mapping file?"):
            mapping_path = _prompt_text("Mapping path (relative to the invocation directory)")
    elif mapping_path is not None:
        _init_error("--mapping is supported only for CSV", field="mapping")

    if dataset in {"nasa-power", "era5-global"}:
        if source_path is None and date_from_value is None and date_to_value is None:
            if not interactive:
                _required_noninteractive(
                    "remote dataset source",
                    "--dataset-path PATH or both --from YYYY-MM-DD and --to YYYY-MM-DD",
                )
            mode = _prompt_choice("Remote source", ("automatic", "existing"), "automatic")
            guided = True
            if mode == "existing":
                source_path = _prompt_text(
                    "Existing acquisition path (relative to the invocation directory)"
                )
            else:
                date_from_value = _prompt_text("First execution date (YYYY-MM-DD)")
                date_to_value = _prompt_text("Last execution date (YYYY-MM-DD)")
        if (
            source_path is not None
            and guided
            and date_from_value is None
            and date_to_value is None
            and _prompt_yes_no("Restrict execution to a date window?")
        ):
            date_from_value = _prompt_text("First execution date (YYYY-MM-DD)")
            date_to_value = _prompt_text("Last execution date (YYYY-MM-DD)")
        if (date_from_value is None) != (date_to_value is None):
            missing = "--to YYYY-MM-DD" if date_to_value is None else "--from YYYY-MM-DD"
            if not interactive:
                _required_noninteractive("complete date range", missing)
            if date_from_value is None:
                date_from_value = _prompt_text("First execution date (YYYY-MM-DD)")
            else:
                date_to_value = _prompt_text("Last execution date (YYYY-MM-DD)")
    elif source_path is not None and dataset != "csv":
        _init_error(f"Dataset {dataset} does not accept --dataset-path", field="dataset_path")
    elif date_from_value is not None or date_to_value is not None:
        _init_error("--from and --to are supported only for NASA POWER and ERA5", field="date_from")

    output_root = args.output_root
    if output_root is None:
        output_root = (
            _prompt_text(
                "Run output root (relative to the invocation directory)", default=".hsb/runs"
            )
            if interactive and guided
            else ".hsb/runs"
        )

    for value, field in (
        (source_path, "dataset_path"),
        (mapping_path, "mapping"),
        (output_root, "output_root"),
    ):
        if value is not None and not value.strip():
            _init_error(f"{field} must be a non-empty path", field=field)
    parsed_from = _parse_init_date(date_from_value, "--from")
    parsed_to = _parse_init_date(date_to_value, "--to")
    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        _init_error("--from must not be after --to", field="date_from")
    assert dataset in INIT_DATASETS and purpose in INIT_PURPOSES
    assert output_root is not None
    return InitSelection(
        dataset,
        purpose,
        _serialized_init_path(source_path, invocation_root, config_path)
        if source_path is not None
        else None,
        _serialized_init_path(mapping_path, invocation_root, config_path)
        if mapping_path is not None
        else None,
        parsed_from,
        parsed_to,
        _serialized_init_path(output_root, invocation_root, config_path),
        _resolved_init_path(output_root, invocation_root),
    )


def initialize(args: argparse.Namespace) -> int:
    invocation_root = Path.cwd().resolve()
    interactive = sys.stdin.isatty()
    guided = False
    output_value = args.output
    if output_value is None:
        if interactive:
            output_value = _prompt_text(
                "Configuration path (relative to the invocation directory)",
                default=".hsb/configs/run.yaml",
            )
            guided = True
        else:
            output_value = ".hsb/configs/run.yaml"
    assert output_value is not None
    output = _resolved_init_path(output_value, invocation_root)
    overwrite = False
    if output.exists():
        if output.is_file() and args.overwrite:
            overwrite = True
        elif output.is_file() and interactive:
            overwrite = _prompt_yes_no(f"Configuration already exists: {output}\nOverwrite?")
        if not overwrite:
            raise DiagnosticError(
                [
                    Diagnostic(
                        "OUTPUT_EXISTS",
                        "error",
                        f"Configuration output already exists: {output}",
                        path=str(output),
                        hint=(
                            "Choose a new path, pass `--overwrite`, or confirm overwrite in an "
                            "interactive terminal."
                        ),
                    )
                ]
            )
    selection = _init_selection(
        args,
        config_path=output,
        invocation_root=invocation_root,
        guided=guided,
    )
    try:
        content = template_yaml(
            dataset=selection.dataset,
            purpose=selection.purpose,
            source_path=selection.source_path,
            mapping_path=selection.mapping_path,
            date_from=selection.date_from,
            date_to=selection.date_to,
            output_root=selection.output_root,
        )
    except ValueError as error:
        _init_error(str(error))
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w" if overwrite else "x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    except OSError as error:
        raise DiagnosticError(
            [
                Diagnostic(
                    "CONFIG_SCHEMA",
                    "error",
                    "Could not write the configuration template",
                    detail=str(error),
                    path=str(output),
                    hint="Choose a writable output path.",
                    cause_type=type(error).__name__,
                )
            ]
        ) from error
    result = {
        "config": str(output),
        "dataset": selection.dataset,
        "purpose": selection.purpose,
        "output_root": str(selection.resolved_output_root),
        "schema_version": RUN_CONTRACT_VERSION,
    }
    if args.json_output:
        emit(result)
    else:
        print(
            f"Created configuration: {output}\n"
            f"Dataset: {selection.dataset}\n"
            f"Purpose: {selection.purpose}\n"
            f"Output root: {selection.resolved_output_root}\n"
            f"Validate it with:\n  hsb validate {output}"
        )
    return 0


def validate(args: argparse.Namespace) -> int:
    loaded = load_yaml(Path(args.config))
    resolved = resolve_config(loaded)
    result = {
        "valid": True,
        "config": str(loaded.path),
        "schema_version": resolved.schema_version,
        "metric": resolved.metric,
        "operation": resolved.operation,
        "dataset": {
            "provider": resolved.dataset.provider,
            "preset": resolved.dataset.preset,
            "path": resolved.dataset.path,
            "mapping": resolved.dataset.mapping,
            "date_from": resolved.dataset.date_from,
            "date_to": resolved.dataset.date_to,
            "accepted_rows": resolved.dataset.accepted_rows,
            "rejected_rows": resolved.dataset.rejected_rows,
            "ignored_headers": resolved.dataset.ignored_headers,
        },
        "targets": [
            {
                "id": target.id,
                "requested_version": target.requested_version,
                "resolved_version": target.resolved_version,
                "version_support": target.version_support,
                "wind_height_m": target.wind_height_m,
                "wind_terrain": target.wind_terrain,
                "enabled": target.enabled,
            }
            for target in resolved.targets
        ],
        "run": {
            "purpose": resolved.purpose,
            "output_root": resolved.output_root,
            "cycles": resolved.cycles,
            "timeout": resolved.timeout,
            "workers": resolved.scheduler.workers,
            "materializers": resolved.scheduler.materializers,
            "parquet": {
                "float_type": resolved.parquet.float_type,
                "float_encoding": resolved.parquet.float_encoding,
            },
        },
        "analysis": {"pairwise": resolved.pairwise},
        "performance": resolved.performance,
        "diagnostics": [diagnostic.as_dict() for diagnostic in resolved.warnings],
    }
    if args.json_output:
        emit(result)
    else:
        if resolved.warnings:
            print(render_diagnostics(resolved.warnings), file=sys.stderr)
        print(
            f"Configuration valid: {loaded.path}\n"
            f"Metric: {resolved.metric}\n"
            f"Dataset: {resolved.dataset.preset or resolved.dataset.provider}\n"
            f"Purpose: {resolved.purpose}\n"
            f"Targets: {len(resolved.enabled_targets)}/{len(resolved.targets)} enabled\n"
            f"Output root: {resolved.output_root}"
        )
    return 0


def info(args: argparse.Namespace) -> int:
    emit(
        {
            "application": "heatstressbench",
            "version": __version__,
            "work_root": str(Path(args.work_root)),
        }
    )
    return 0


def diagnose(args: argparse.Namespace) -> int:
    preset = None
    provider = None
    if args.config:
        resolved = resolve_config(load_yaml(Path(args.config)))
        preset = resolved.dataset.preset
        provider = resolved.dataset.provider
    report = doctor.diagnose(
        Path(args.work_root),
        preset,
        provider=provider,
        require_docker=args.config is not None,
    )
    if args.json_output:
        emit(report)
    else:
        for check in report["checks"]:
            print(f"{str(check['status']).upper():7} {check['summary']}")
    return 0 if report["ready"] else 2

"""Configuration and environment command handlers."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from heatstressbench import __version__
from heatstressbench.app import doctor
from heatstressbench.app.commands.common import emit
from heatstressbench.app.config import load_yaml, resolve_config, template_yaml
from heatstressbench.app.diagnostics import Diagnostic, DiagnosticError, render_diagnostics
from heatstressbench.app.manifests import RUN_CONTRACT_VERSION


def initialize(args: argparse.Namespace) -> int:
    output = Path(args.output).expanduser().resolve()
    if output.exists():
        raise DiagnosticError(
            [
                Diagnostic(
                    "OUTPUT_EXISTS",
                    "error",
                    f"Configuration output already exists: {output}",
                    path=str(output),
                    hint="Choose a new path or remove the existing file explicitly.",
                )
            ]
        )
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(template_yaml())
    except OSError as error:
        raise DiagnosticError(
            [
                Diagnostic(
                    "CONFIG_SCHEMA",
                    "Could not write the configuration template",
                    detail=str(error),
                    path=str(output),
                    hint="Choose a writable output path.",
                    cause_type=type(error).__name__,
                )
            ]
        ) from error
    result = {"config": str(output), "schema_version": RUN_CONTRACT_VERSION}
    if args.json_output:
        emit(result)
    else:
        print(f"Created configuration: {output}\nValidate it with:\n  hsb validate {output}")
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

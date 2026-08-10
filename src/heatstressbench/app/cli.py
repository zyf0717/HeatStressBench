"""The supported HeatStressBench command-line application."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from heatstressbench import __version__
from heatstressbench.app import doctor
from heatstressbench.app.analysis.performance import validate_wbgt_performance_output
from heatstressbench.app.catalog import describe, ids, load
from heatstressbench.app.config import load_yaml, resolve_config, template_yaml
from heatstressbench.app.data.service import BuildInputs
from heatstressbench.app.data.service import provider as data_provider
from heatstressbench.app.diagnostics import Diagnostic, DiagnosticError, render_diagnostics
from heatstressbench.app.manifests import RUN_CONTRACT_VERSION
from heatstressbench.app.registry import manifest_provider
from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.service import prepare as prepare_target
from heatstressbench.app.targets.versions import default_version, listed_versions, resolve_version
from heatstressbench.errors import HeatStressBenchError, RecordError
from heatstressbench.framework.execution import (
    container_command,
    remove_tree,
    resolve_image_identity,
    run_process,
    stage_container_input,
)


def _positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _json(value: object) -> object:
    if is_dataclass(value):
        return _json(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    return value


def _emit(value: object) -> None:
    print(json.dumps(_json(value), sort_keys=True, separators=(",", ":")))


def _init(args: argparse.Namespace) -> object:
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
        _emit(result)
    else:
        print(f"Created configuration: {output}\nValidate it with:\n  hsb validate {output}")
    return result


def _validate_config(args: argparse.Namespace) -> object:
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
                "enabled": target.enabled,
            }
            for target in resolved.targets
        ],
        "run": {
            "mode": resolved.mode,
            "output_root": resolved.output_root,
            "cycles": resolved.cycles,
            "timeout": resolved.timeout,
            "workers": resolved.scheduler.workers,
            "materializers": resolved.scheduler.materializers,
        },
        "analysis": {"pairwise": resolved.pairwise},
        "performance": resolved.performance,
        "diagnostics": [diagnostic.as_dict() for diagnostic in resolved.warnings],
    }
    if args.json_output:
        _emit(result)
    else:
        if resolved.warnings:
            print(render_diagnostics(resolved.warnings), file=sys.stderr)
        print(
            f"Configuration valid: {loaded.path}\n"
            f"Metric: {resolved.metric}\n"
            f"Dataset: {resolved.dataset.preset or resolved.dataset.provider}\n"
            f"Mode: {resolved.mode}\n"
            f"Targets: {len(resolved.enabled_targets)}/{len(resolved.targets)} enabled\n"
            f"Output root: {resolved.output_root}"
        )
    return result


def _preset(reference: str) -> tuple[str, Path]:
    definition, path, _ = load("presets", reference)
    provider_id = manifest_provider(definition)
    data_provider(provider_id)
    return provider_id, path


def _data(args: argparse.Namespace) -> object:
    preset = args.preset
    provider_id, preset_path = _preset(preset)
    provider = data_provider(provider_id)
    if args.action == "acquire":
        output = Path(args.output)
        if provider.acquire is None:
            raise RecordError(f"preset does not acquire remote data: {preset}")
        result = provider.acquire(preset_path, output)
        return _json(result)

    bundle = Path(args.output if args.action == "build" else args.bundle)
    if args.action == "build":
        if provider_id != "generated" and args.rows is not None:
            raise RecordError("--rows is supported only for Generator N")
        result = provider.build(
            bundle,
            BuildInputs(
                preset_path,
                Path(args.source) if args.source else None,
                Path(args.mapping) if args.mapping else None,
                Path(args.source_notes) if args.source_notes else None,
                args.rows,
            ),
        )
        return _json(result)
    return _json(provider.verify(bundle, preset_path, Path(args.source) if args.source else None))


def _target(args: argparse.Namespace) -> object:
    if args.action == "inspect":
        return _json(check_target(args.target, args.version))
    if args.action == "build":
        return _json(
            prepare_target(
                args.target,
                version=args.version,
                source=Path(args.source).resolve() if args.source else None,
                image=args.image,
                build_args=args.build_arg,
            )
        )

    result = check_target(args.target, args.version)
    target_id = result["target"]
    configuration = resolve_target_configuration(str(target_id), args.variant, args.version)
    workload = Path(args.workload).resolve()
    try:
        row_count = sum(1 for _ in workload.open(encoding="ascii")) - 1
    except (OSError, UnicodeDecodeError) as error:
        raise RecordError("target check workload is unavailable") from error
    if row_count < 1:
        raise RecordError("target check workload has no rows")
    workspace = Path(args.work_root) / f"target-check-{uuid.uuid4().hex}"
    try:
        output = workspace / "output"
        output.mkdir(parents=True, mode=0o777)
        output.chmod(0o777)
        staged_workload = stage_container_input(workload, workspace / "input/workload.csv")
        staged_configuration = workspace / "input/run-config.json"
        staged_configuration.parent.mkdir(parents=True, exist_ok=True)
        staged_configuration.write_bytes(configuration.content)
        staged_configuration.chmod(0o444)
        image_id = resolve_image_identity(args.image)
        name = f"hsb-check-{target_id}-{uuid.uuid4().hex[:8]}"
        measurement = run_process(
            container_command(
                image=image_id,
                image_id=image_id,
                workload=staged_workload,
                output=output,
                run_config=staged_configuration,
                cycles=args.cycles,
                name=name,
                cpu=None,
            ),
            args.timeout,
            name,
        )
        if measurement.returncode or measurement.cleanup_returncode not in {None, 0}:
            raise RecordError(f"target execution check failed: {asdict(measurement)}")
        result["execution"] = {
            "configuration_sha256": configuration.sha256,
            "image_id": image_id,
            "measurement": asdict(measurement),
            "transport": validate_wbgt_performance_output(
                output, str(target_id), row_count * args.cycles, args.cycles
            ),
        }
        return _json(result)
    finally:
        remove_tree(workspace)


def _catalog(args: argparse.Namespace) -> object:
    if args.action == "list":
        return {"ids": ids(args.kind), "kind": args.kind}
    return describe(args.kind, args.reference)


def _public_catalog(args: argparse.Namespace) -> object:
    kind = "presets" if args.command == "datasets" else args.command
    records = []
    for reference in ids(kind):
        definition, _, digest = load(kind, reference)
        record = {"id": reference, "sha256": digest}
        if kind == "presets":
            record["provider"] = definition.get("provider")
            compatible = []
            for target_id in ids("targets"):
                for version in listed_versions(target_id):
                    resolved = resolve_version(target_id, version)
                    if any(claim["dataset"] == reference for claim in resolved.tested):
                        compatible.append({"target": target_id, "version": version})
            record["tested_targets"] = compatible
        elif kind == "targets":
            record["display_name"] = definition.get("display_name", reference)
            record["default_version"] = default_version(reference)
            record["versions"] = [
                {
                    "version": version,
                    "tested": resolve_version(reference, version).tested,
                }
                for version in listed_versions(reference)
            ]
        elif kind == "metrics":
            record["operations"] = definition.get("operations", [])
        records.append(record)
    result = {args.command: records}
    if args.json_output:
        _emit(result)
    else:
        for record in records:
            suffix = (
                record.get("provider")
                or record.get("display_name")
                or ", ".join(str(value) for value in record.get("operations", []))
            )
            print(f"{record['id']}" + (f"\t{suffix}" if suffix else ""))
    return result


def _analyze(args: argparse.Namespace) -> object:
    from heatstressbench.app.run.service import analyze

    result = analyze(Path(args.run), overwrite=bool(args.overwrite))
    if args.json_output:
        _emit(result)
    else:
        print(
            f"Pairwise analysis complete: {result['run']}/analysis/pairwise\n"
            f"Manifest: {result['manifest']}"
        )
    return result


def _run_config(args: argparse.Namespace) -> object:
    from heatstressbench.app.run.service import execute

    result = execute(
        Path(args.config),
        dataset_source=Path(args.dataset_source) if args.dataset_source else None,
    )
    manifest = result["manifest"]
    state = result["state"]
    assert isinstance(manifest, dict) and isinstance(state, dict)
    if args.json_output:
        _emit(result)
    else:
        run = result["run"]
        targets = manifest["execution"]["target_order"]
        analysis = state["analysis"]
        dataset = manifest.get("dataset")
        rows = dataset.get("accepted_rows") if isinstance(dataset, dict) else None
        analysis_label = (
            "Performance summary" if manifest.get("mode") == "performance" else "Pairwise analysis"
        )
        print(
            f"Run succeeded: {run}\n"
            f"Targets: {len(targets)}/{len(targets)} succeeded\n"
            + (f"Rows: {rows}\n" if isinstance(rows, int) else "")
            + f"{analysis_label}: {analysis['status']}\n"
            f"Manifest: {run}/run-manifest.json\n"
            f"Results: {run}/results\n"
            f"Bundle: {run}/bundle-manifest.json"
        )
        for contribution in result.get("contributions", []):
            print(
                f"\n{contribution['target']} {contribution['version']} verified but is not catalogued.\n"
                f"Contribution candidate: {contribution['directory']}\n"
                f"Open an issue: {contribution['issue_url']}\n"
                f"Or propose the replacement catalogue: {contribution['pr_url']}"
            )
    return result


def _resume_run(args: argparse.Namespace) -> object:
    from heatstressbench.app.run.service import resume_run

    result = resume_run(
        Path(args.run),
        dataset_source=Path(args.dataset_source) if args.dataset_source else None,
    )
    if args.json_output:
        _emit(result)
    else:
        label = (
            "Run already completed"
            if result.get("already_completed")
            else "Run resumed successfully"
        )
        print(f"{label}: {Path(args.run).resolve()}")
    return result


def _status_run(args: argparse.Namespace) -> object:
    from heatstressbench.app.run.service import status

    result = status(Path(args.run))
    if args.json_output:
        _emit(result)
    else:
        units = result["units"]
        print(
            f"Run: {result['run']}\n"
            f"Phase: {result['phase']}\n"
            f"Units: {units['succeeded']} succeeded, {units['failed']} failed, "
            f"{units['running']} running\n"
            f"Dataset: {result['reproduction']['dataset']}\n"
            f"Runtime images: {result['reproduction']['runtime_images']}\n"
            f"Upstream sources: {result['reproduction']['upstream_sources']}"
        )
        for contribution in result.get("contributions", []):
            print(f"Contribution candidate: {contribution}")
    return result


def _verify_run(args: argparse.Namespace) -> object:
    from heatstressbench.app.run.service import verify_run

    result = verify_run(
        Path(args.run),
        dataset_source=Path(args.dataset_source) if args.dataset_source else None,
        workers=args.workers,
    )
    if args.json_output:
        _emit(result)
    else:
        suffix = " and checkpointed" if result["persisted"] else " without changing state"
        print(f"Run verified{suffix}: {Path(args.run).resolve()}")
    return result


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="hsb")
    root.add_argument("--work-root", default=".hsb/work", metavar="PATH")
    root.add_argument("--debug", action="store_true")
    commands = root.add_subparsers(dest="command", required=True)
    init_command = commands.add_parser("init")
    init_command.add_argument("output", nargs="?", default="run.yaml")
    init_command.add_argument("--json", action="store_true", dest="json_output")
    validate_command = commands.add_parser("validate")
    validate_command.add_argument("config")
    validate_command.add_argument("--json", action="store_true", dest="json_output")
    run_command = commands.add_parser("run")
    run_command.add_argument("config")
    run_command.add_argument("--dataset-source")
    run_command.add_argument("--json", action="store_true", dest="json_output")
    resume_command = commands.add_parser("resume")
    resume_command.add_argument("run")
    resume_command.add_argument("--dataset-source")
    resume_command.add_argument("--json", action="store_true", dest="json_output")
    verify_command = commands.add_parser("verify")
    verify_command.add_argument("run")
    verify_command.add_argument("--dataset-source")
    verify_command.add_argument(
        "--workers",
        type=_positive_integer,
        metavar="N",
        help="maximum shards to verify concurrently (default: automatic)",
    )
    verify_command.add_argument("--json", action="store_true", dest="json_output")
    status_command = commands.add_parser("status")
    status_command.add_argument("run")
    status_command.add_argument("--json", action="store_true", dest="json_output")
    analyze_command = commands.add_parser("analyze")
    analyze_command.add_argument("run")
    analyze_command.add_argument("--overwrite", action="store_true")
    analyze_command.add_argument("--json", action="store_true", dest="json_output")
    commands.add_parser("info")
    doctor_command = commands.add_parser("doctor")
    doctor_command.add_argument("config", nargs="?")
    doctor_command.add_argument("--json", action="store_true", dest="json_output")

    for name in ("datasets", "targets", "metrics"):
        public_catalog = commands.add_parser(name)
        public_catalog.add_argument("--json", action="store_true", dest="json_output")

    catalog = commands.add_parser("catalog").add_subparsers(dest="action", required=True)
    catalog_list = catalog.add_parser("list")
    catalog_list.add_argument("kind", choices=("metrics", "presets", "targets"))
    catalog_show = catalog.add_parser("show")
    catalog_show.add_argument("kind", choices=("metrics", "presets", "targets"))
    catalog_show.add_argument("reference")

    data = commands.add_parser("data").add_subparsers(dest="action", required=True)
    acquire = data.add_parser("acquire")
    acquire.add_argument("preset")
    acquire.add_argument("output")
    build = data.add_parser("build")
    build.add_argument("preset")
    build.add_argument("output")
    build.add_argument("--source")
    build.add_argument("--mapping")
    build.add_argument("--source-notes")
    build.add_argument(
        "--rows",
        type=int,
        help="Generator N row count (default: 4096)",
    )
    verify = data.add_parser("verify")
    verify.add_argument("preset")
    verify.add_argument("bundle")
    verify.add_argument("--source")

    target = commands.add_parser("target").add_subparsers(dest="action", required=True)
    inspect = target.add_parser("inspect")
    inspect.add_argument("target")
    inspect.add_argument("--version")
    build_target = target.add_parser("build")
    build_target.add_argument("target")
    build_target.add_argument("image")
    build_target.add_argument("--version")
    build_target.add_argument("--source")
    build_target.add_argument("--build-arg", action="append", default=[])
    run_target = target.add_parser("run")
    run_target.add_argument("target")
    run_target.add_argument("image")
    run_target.add_argument("workload")
    run_target.add_argument("--version")
    run_target.add_argument(
        "--variant",
        choices=("decomposition", "generated", "nasa-power", "era5"),
        default="generated",
    )
    run_target.add_argument("--cycles", type=int, default=1)
    run_target.add_argument("--timeout", type=int, default=300)

    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            _init(args)
            return 0
        if args.command == "validate":
            _validate_config(args)
            return 0
        if args.command == "run":
            _run_config(args)
            return 0
        if args.command == "resume":
            _resume_run(args)
            return 0
        if args.command == "verify":
            _verify_run(args)
            return 0
        if args.command == "status":
            _status_run(args)
            return 0
        if args.command in {"datasets", "targets", "metrics"}:
            _public_catalog(args)
            return 0
        if args.command == "analyze":
            _analyze(args)
            return 0
        if args.command == "info":
            result: Any = {
                "application": "heatstressbench",
                "version": __version__,
                "work_root": str(Path(args.work_root)),
            }
        elif args.command == "doctor":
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
                _emit(report)
            else:
                for check in report["checks"]:
                    print(f"{str(check['status']).upper():7} {check['summary']}")
            return 0 if report["ready"] else 2
        elif args.command == "catalog":
            result = _catalog(args)
        elif args.command == "data":
            result = _data(args)
        elif args.command == "target":
            result = _target(args)
        else:
            raise AssertionError(f"unhandled command: {args.command}")
        _emit(result)
        return 0
    except DiagnosticError as error:
        if getattr(args, "json_output", False):
            _emit(
                {
                    "valid": False,
                    "diagnostics": [diagnostic.as_dict() for diagnostic in error.diagnostics],
                }
            )
        else:
            print(render_diagnostics(error.diagnostics), file=sys.stderr)
        return 2
    except (HeatStressBenchError, OSError, ValueError) as error:
        if args.debug:
            raise
        if getattr(args, "json_output", False):
            _emit({"error": str(error), "type": type(error).__name__})
        else:
            print(
                f"{type(error).__name__}: {error}\nRerun with --debug for a traceback.",
                file=sys.stderr,
            )
        return 2

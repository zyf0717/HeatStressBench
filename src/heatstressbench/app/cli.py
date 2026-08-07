"""The supported HeatStressBench command-line application."""

from __future__ import annotations

import argparse
import json
import uuid
from dataclasses import asdict, is_dataclass
from datetime import date
from pathlib import Path
from typing import Any

from heatstressbench import __version__
from heatstressbench.app import campaigns, doctor, runs
from heatstressbench.app.audit import audit_campaign
from heatstressbench.app.catalog import describe, ids, load
from heatstressbench.app.data.service import BuildInputs
from heatstressbench.app.data.service import handler as data_handler
from heatstressbench.app.registry import manifest_handler
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.targets import prepare as prepare_target
from heatstressbench.app.wbgt.performance import validate_wbgt_performance_output
from heatstressbench.errors import CampaignError, HeatStressBenchError, RecordError
from heatstressbench.framework.execution import (
    container_command,
    remove_tree,
    resolve_image_identity,
    run_process,
    stage_container_input,
)


def _json(value: object) -> object:
    if is_dataclass(value):
        return _json(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    return value


def _emit(value: object) -> None:
    print(json.dumps(_json(value), sort_keys=True, separators=(",", ":")))


def _response(result: object) -> dict[str, object]:
    return {"exploratory": True, "result": _json(result)}


def _profile(reference: str) -> tuple[str, Path]:
    definition, path, _ = load("profiles", reference)
    handler_id = manifest_handler(definition)
    data_handler(handler_id)
    return handler_id, path


def _data(args: argparse.Namespace) -> object:
    profile = args.profile
    handler_id, profile_path = _profile(profile)
    handler = data_handler(handler_id)
    if args.action == "acquire":
        output = Path(args.output)
        if handler.acquire is None:
            raise RecordError(f"profile does not acquire remote data: {profile}")
        result = handler.acquire(profile_path, output)
        return _response(result)

    bundle = Path(args.output if args.action == "build" else args.bundle)
    if args.action == "build":
        if handler_id != "generated" and args.rows is not None:
            raise RecordError("--rows is supported only for Generator N")
        result = handler.build(
            bundle,
            BuildInputs(
                profile_path,
                Path(args.source) if args.source else None,
                Path(args.mapping) if args.mapping else None,
                Path(args.source_notes) if args.source_notes else None,
                args.rows,
            ),
        )
        return _response(result)
    return _response(handler.verify(bundle))


def _target(args: argparse.Namespace) -> object:
    if args.action == "inspect":
        return _response(check_target(args.target))
    if args.action == "build":
        return _response(
            prepare_target(
                args.target,
                source=Path(args.source).resolve() if args.source else None,
                image=args.image,
                build_args=args.build_arg,
                variant=args.variant,
            )
        )

    result = check_target(args.target)
    configuration, configuration_path, configuration_digest = load(
        "configurations", args.configuration
    )
    target_id = result["target"]
    configured_targets = configuration.get("targets")
    if configuration.get("target_id") != target_id and not (
        isinstance(configured_targets, dict) and target_id in configured_targets
    ):
        raise RecordError("run configuration does not identify the target")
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
        staged_configuration = stage_container_input(
            configuration_path, workspace / "input/run-config.json"
        )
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
            "configuration_sha256": configuration_digest,
            "image_id": image_id,
            "measurement": asdict(measurement),
            "transport": validate_wbgt_performance_output(
                output, str(target_id), row_count * args.cycles, args.cycles
            ),
        }
        return _response(result)
    finally:
        remove_tree(workspace)


def _bindings(args: argparse.Namespace) -> dict[str, Path]:
    values: dict[str, Path] = {}
    for binding in args.input:
        name, separator, reference = binding.partition("=")
        if not separator or not name or name in values:
            raise RecordError("run inputs must be distinct NAME=PATH bindings")
        path = Path(reference).expanduser().resolve()
        if not path.exists():
            raise RecordError(f"input path is unavailable: {path}")
        values[name] = path
    return values


def _workflow(args: argparse.Namespace) -> object:
    if args.action == "report":
        return _response(runs.report(Path(args.workspace), Path(args.output)))
    if args.action == "resume":
        return _response(runs.resume(Path(args.workspace)))

    definition, _, _ = load("runs", args.definition)
    inputs = _bindings(args)
    workspace = (
        Path(args.workspace) if args.workspace else Path(".hsb/runs") / f"run-{uuid.uuid4().hex}"
    )
    return _response(runs.start(definition, inputs, workspace))


def _catalog(args: argparse.Namespace) -> object:
    if args.action == "list":
        return {"exploratory": True, "ids": ids(args.kind), "kind": args.kind}
    return {"exploratory": True, **describe(args.kind, args.reference)}


def _campaign(args: argparse.Namespace) -> object:
    if args.action == "audit":
        return audit_campaign(Path(args.output))
    if args.action == "analyze":
        from heatstressbench.app.campaigns.analysis import (
            analyze_campaign,
            default_analysis_output,
            write_campaign_analysis,
        )

        campaign = Path(args.campaign)
        output = Path(args.output) if args.output else default_analysis_output(campaign)
        return _response(
            write_campaign_analysis(
                analyze_campaign(campaign), output, overwrite=bool(args.overwrite)
            )
        )
    output = Path(args.output)
    if args.verification_workers is not None and args.verification_workers < 1:
        raise CampaignError("--verification-workers must be a positive integer")
    if args.action == "start":
        if args.workers is not None and args.workers < 1:
            raise CampaignError("--workers must be a positive integer")
        if args.materializers is not None and args.materializers < 1:
            raise CampaignError("--materializers must be a positive integer")
        target_order = campaigns.resolve_targets(args.target)
        images = (
            campaigns.resolve_images(args.image)
            if args.target is None
            else campaigns.resolve_images(args.image, targets=target_order)
        )
        options = {"cycles": args.cycles, "timeout": args.timeout}
        if args.target is not None:
            options["target_order"] = target_order
        if args.diagnostics:
            options["diagnostics"] = True
        if args.max_rows_per_shard is not None:
            options["maximum_rows_per_shard"] = args.max_rows_per_shard
        if args.workers is not None:
            options["maximum_workers"] = args.workers
        if args.materializers is not None:
            options["maximum_materializers"] = args.materializers
        if args.verification_workers is not None:
            options["verification_workers"] = args.verification_workers
        if args.date_from is not None:
            options["date_from"] = args.date_from
        if args.date_to is not None:
            options["date_to"] = args.date_to
        result = campaigns.start(Path(args.dataset), output, images, **options)
    else:
        options = {}
        if args.dataset:
            options["dataset"] = Path(args.dataset)
        if args.verification_workers is not None:
            options["verification_workers"] = args.verification_workers
        operation = campaigns.resume if args.action == "resume" else campaigns.verify
        result = operation(output, **options)
    return _response(result)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="hsb")
    root.add_argument("--work-root", default=".hsb/work", metavar="PATH")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("info")
    doctor_command = commands.add_parser("doctor")
    doctor_command.add_argument("--profile")

    catalog = commands.add_parser("catalog").add_subparsers(dest="action", required=True)
    catalog_list = catalog.add_parser("list")
    catalog_list.add_argument(
        "kind", choices=("configurations", "profiles", "runs", "targets", "wbgt")
    )
    catalog_show = catalog.add_parser("show")
    catalog_show.add_argument(
        "kind", choices=("configurations", "profiles", "runs", "targets", "wbgt")
    )
    catalog_show.add_argument("reference")

    data = commands.add_parser("data").add_subparsers(dest="action", required=True)
    acquire = data.add_parser("acquire")
    acquire.add_argument("profile")
    acquire.add_argument("output")
    build = data.add_parser("build")
    build.add_argument("profile")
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
    verify.add_argument("profile")
    verify.add_argument("bundle")

    target = commands.add_parser("target").add_subparsers(dest="action", required=True)
    inspect = target.add_parser("inspect")
    inspect.add_argument("target")
    build_target = target.add_parser("build")
    build_target.add_argument("target")
    build_target.add_argument("image")
    build_target.add_argument("--source")
    build_target.add_argument(
        "--variant",
        choices=("decomposition", "generated", "nasa-power", "era5"),
        default="generated",
    )
    build_target.add_argument("--build-arg", action="append", default=[])
    run_target = target.add_parser("run")
    run_target.add_argument("target")
    run_target.add_argument("image")
    run_target.add_argument("workload")
    run_target.add_argument("configuration")
    run_target.add_argument("--cycles", type=int, default=1)
    run_target.add_argument("--timeout", type=int, default=300)

    workflow = commands.add_parser("workflow").add_subparsers(dest="action", required=True)
    workflow_start = workflow.add_parser("start")
    workflow_start.add_argument("definition")
    workflow_start.add_argument("--input", action="append", default=[], metavar="NAME=PATH")
    workflow_start.add_argument("--workspace")
    workflow_resume = workflow.add_parser("resume")
    workflow_resume.add_argument("workspace")
    workflow_report = workflow.add_parser("report")
    workflow_report.add_argument("workspace")
    workflow_report.add_argument("output")

    campaign = commands.add_parser("campaign").add_subparsers(dest="action", required=True)
    campaign_start = campaign.add_parser("start")
    campaign_start.add_argument("dataset")
    campaign_start.add_argument("output")
    campaign_start.add_argument("--image", action="append", required=True, metavar="TARGET=IMAGE")
    campaign_start.add_argument("--target", action="append")
    campaign_start.add_argument("--cycles", type=int, default=1)
    campaign_start.add_argument(
        "--timeout",
        type=int,
        help="per-target override in seconds (default: 240 per 100,000 rows or part thereof)",
    )
    campaign_start.add_argument(
        "--max-rows-per-shard",
        type=int,
        help="maximum candidate rows per shard (default: 1,055,544)",
    )
    campaign_start.add_argument("--workers", type=int, default=None)
    campaign_start.add_argument("--materializers", type=int, default=None)
    campaign_start.add_argument("--verification-workers", type=int, default=None)
    campaign_start.add_argument("--diagnostics", action="store_true")
    campaign_start.add_argument("--date-from", type=date.fromisoformat)
    campaign_start.add_argument("--date-to", type=date.fromisoformat)
    campaign_resume = campaign.add_parser("resume")
    campaign_resume.add_argument("output")
    campaign_resume.add_argument("--dataset")
    campaign_resume.add_argument("--verification-workers", type=int, default=None)
    campaign_verify = campaign.add_parser("verify")
    campaign_verify.add_argument("output")
    campaign_verify.add_argument("--dataset")
    campaign_verify.add_argument("--verification-workers", type=int, default=None)
    campaign_audit = campaign.add_parser("audit")
    campaign_audit.add_argument("output")
    campaign_analyze = campaign.add_parser("analyze")
    campaign_analyze.add_argument("campaign")
    campaign_analyze.add_argument("--output")
    campaign_analyze.add_argument("--overwrite", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "info":
            result: Any = {
                "application": "heatstressbench",
                "exploratory": True,
                "version": __version__,
                "work_root": str(Path(args.work_root)),
            }
        elif args.command == "doctor":
            report = doctor.diagnose(Path(args.work_root), args.profile)
            result = _response(report)
            _emit(result)
            return 0 if report["ready"] else 2
        elif args.command == "catalog":
            result = _catalog(args)
        elif args.command == "data":
            result = _data(args)
        elif args.command == "target":
            result = _target(args)
        elif args.command == "workflow":
            result = _workflow(args)
        else:
            result = _campaign(args)
        _emit(result)
        return 0
    except (HeatStressBenchError, OSError, ValueError) as error:
        _emit({"error": str(error), "exploratory": True, "type": type(error).__name__})
        return 2

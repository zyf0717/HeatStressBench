"""The supported HeatStressBench command-line application."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from heatstressbench import __version__
from heatstressbench.app import runs
from heatstressbench.app.catalog import describe, ids, load
from heatstressbench.app.data.bundle import verify_dataset_bundle
from heatstressbench.app.data.era5 import (
    acquire_era5,
    build_era5_bundle,
    verify_era5_bundle,
)
from heatstressbench.app.data.generator_n import generate_bundle, verify_bundle
from heatstressbench.app.data.local_csv import build_local_csv_bundle
from heatstressbench.app.data.nasa_power import (
    acquire_nasa_power,
    build_nasa_power_bundle,
    verify_nasa_power_bundle,
)
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.targets import prepare as prepare_target
from heatstressbench.app.wbgt.performance import validate_wbgt_performance_output
from heatstressbench.errors import HeatStressBenchError, RecordError
from heatstressbench.framework.evidence import EvidenceStore
from heatstressbench.framework.execution import container_command, run_process
from heatstressbench.framework.records import file_inventory, read_object, sha256_file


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


def _progress(message: str) -> None:
    print(message, file=sys.stderr)


def _store(args: argparse.Namespace) -> EvidenceStore:
    return EvidenceStore(Path(args.evidence_root))


def _path_identity(path: Path | None) -> dict[str, object] | None:
    if path is None:
        return None
    resolved = path.expanduser().resolve()
    if resolved.is_file():
        return {
            "path": str(resolved),
            "sha256": sha256_file(resolved),
            "size": resolved.stat().st_size,
        }
    if resolved.is_dir():
        return {"files": file_inventory(resolved), "path": str(resolved)}
    return {"path": str(resolved), "unavailable": True}


def _record(
    args: argparse.Namespace,
    *,
    kind: str,
    method: str,
    subject: dict[str, object],
    artifacts: dict[str, Path] | None = None,
    status: str = "succeeded",
    failures: list[str] | None = None,
    dependencies: list[str] | None = None,
) -> dict[str, object] | None:
    if getattr(args, "no_evidence", False):
        return None
    store = _store(args)
    record = store.create_record(
        kind=kind,
        method=method,
        subject=subject,
        artifacts=artifacts,
        status=status,
        failures=failures,
        dependencies=dependencies,
    )
    pin_name = getattr(args, "pin", None)
    if pin_name:
        store.pin(f"record:{record['id']}", pin_name)
    return record


def _with_evidence(
    args: argparse.Namespace,
    *,
    kind: str,
    method: str,
    operation: Callable[[], tuple[object, dict[str, Path]]],
    subject: dict[str, object],
    dependencies: list[str] | None = None,
) -> dict[str, object]:
    if getattr(args, "no_evidence", False) and getattr(args, "pin", None):
        raise RecordError("--pin conflicts with --no-evidence")
    try:
        result, artifacts = operation()
    except Exception as error:
        record = _record(
            args,
            kind=kind,
            method=method,
            subject=subject,
            status="failed",
            failures=[str(error)],
            dependencies=dependencies,
        )
        if record is not None:
            _progress(f"recorded failed operation as record:{record['id']}")
        raise
    record = _record(
        args,
        kind=kind,
        method=method,
        subject=subject,
        artifacts=artifacts,
        dependencies=dependencies,
    )
    response = {"exploratory": True, "result": _json(result)}
    if record is not None:
        response["record"] = f"record:{record['id']}"
        _progress(f"recorded operation as record:{record['id']}")
    return response


def _add_evidence_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--no-evidence", action="store_true")
    group.add_argument("--pin", metavar="NAME")


def _profile(reference: str) -> tuple[str, Path, str]:
    definition, path, digest = load("profiles", reference)
    provider = definition.get("provider")
    if provider is None and definition.get("profile_id") == "hsb-era5-land-2025-pilot-v1":
        provider = "era5"
    if provider not in {"generated", "local-csv", "nasa-power", "era5"}:
        raise RecordError(f"data profile provider is unsupported: {reference}")
    return str(provider), path, digest


def _data(args: argparse.Namespace) -> object:
    if args.action == "list":
        return {"exploratory": True, "profiles": ids("profiles")}
    profile = args.profile
    provider, profile_path, profile_digest = _profile(profile)
    if args.action == "acquire":
        output = Path(args.output)

        def operation() -> tuple[object, dict[str, Path]]:
            if provider == "nasa-power":
                result = acquire_nasa_power(output)
            elif provider == "era5":
                result = acquire_era5(profile_path, output)
            else:
                raise RecordError(f"profile does not acquire remote data: {profile}")
            return result, {"output": output}

        return _with_evidence(
            args,
            kind="data-acquisition",
            method=f"{profile}-acquire-v1",
            operation=operation,
            subject={
                "output": str(output),
                "profile": profile,
                "profile_sha256": profile_digest,
            },
        )
    bundle = Path(args.output if args.action == "build" else args.bundle)
    if args.action == "build":

        def operation() -> tuple[object, dict[str, Path]]:
            source = Path(args.source) if args.source else None
            if provider == "generated":
                result = generate_bundle(bundle)
            elif provider == "local-csv":
                if source is None or not args.mapping:
                    raise RecordError("local-csv build requires --source and --mapping")
                result = build_local_csv_bundle(source, Path(args.mapping), bundle)
            elif provider == "nasa-power":
                if source is None:
                    raise RecordError("NASA POWER build requires --source")
                result = build_nasa_power_bundle(
                    source, Path(args.source_notes) if args.source_notes else None, bundle
                )
            elif provider == "era5":
                required = (args.source_notes, args.land, args.minor_islands, args.coastline)
                if source is None or not all(required):
                    raise RecordError(
                        "ERA5 build requires --source, --source-notes, --land, "
                        "--minor-islands, and --coastline"
                    )
                result = build_era5_bundle(
                    source,
                    profile_path,
                    Path(args.source_notes),
                    Path(args.land),
                    Path(args.minor_islands),
                    Path(args.coastline),
                    bundle,
                )
            else:
                raise RecordError(f"unknown data profile: {profile}")
            return result, {"bundle": bundle}

        return _with_evidence(
            args,
            kind="data-build",
            method=f"{profile}-build-v1",
            operation=operation,
            subject={
                "output": str(bundle),
                "profile": profile,
                "profile_sha256": profile_digest,
                "source": _path_identity(Path(args.source)) if args.source else None,
                "supporting_inputs": {
                    name: _path_identity(Path(value)) if value else None
                    for name, value in {
                        "coastline": args.coastline,
                        "land": args.land,
                        "mapping": args.mapping,
                        "minor_islands": args.minor_islands,
                        "source_notes": args.source_notes,
                    }.items()
                },
            },
        )

    def operation() -> tuple[object, dict[str, Path]]:
        if provider == "generated":
            result = verify_bundle(bundle)
        elif provider == "nasa-power":
            result = verify_nasa_power_bundle(bundle)
        elif provider == "era5":
            result = verify_era5_bundle(bundle)
        elif provider == "local-csv":
            result = verify_dataset_bundle(bundle)
        else:
            raise RecordError(f"unknown data profile: {profile}")
        return result, {}

    return _with_evidence(
        args,
        kind="data-verification",
        method=f"{profile}-verify-v1",
        operation=operation,
        subject={"bundle": _path_identity(bundle), "profile": profile},
    )


def _target(args: argparse.Namespace) -> object:
    if args.action == "list":
        return {"exploratory": True, "targets": ids("targets")}
    if args.action == "show":
        return {"exploratory": True, **describe("targets", args.target)}
    if args.action == "check":
        supplied = (args.image, args.workload, args.configuration)
        if any(supplied) and not all(supplied):
            raise RecordError(
                "target execution check requires --image, --workload, and --configuration"
            )

        def operation() -> tuple[object, dict[str, Path]]:
            result = check_target(args.target)
            if not all(supplied):
                return result, {}
            assert args.image and args.workload and args.configuration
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
            workspace = _store(args).work / f"target-check-{uuid.uuid4().hex}"
            output = workspace / "output"
            output.mkdir(parents=True, mode=0o777)
            output.chmod(0o777)
            name = f"hsb-check-{target_id}-{uuid.uuid4().hex[:8]}"
            measurement = run_process(
                container_command(
                    image=args.image,
                    workload=workload,
                    output=output,
                    run_config=configuration_path,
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
                "measurement": asdict(measurement),
                "transport": validate_wbgt_performance_output(
                    output, str(target_id), row_count * args.cycles, args.cycles
                ),
            }
            return result, {"output": output}

        return _with_evidence(
            args,
            kind="target-check",
            method="isolated-target-check-v1",
            operation=operation,
            subject={"image": args.image, "target": args.target},
        )

    def operation() -> tuple[object, dict[str, Path]]:
        result = prepare_target(
            args.target,
            source=Path(args.source).resolve() if args.source else None,
            image=args.image,
            build_args=args.build_arg,
            variant=args.variant,
        )
        return result, {}

    return _with_evidence(
        args,
        kind="target-preparation",
        method="docker-target-prepare-v1",
        operation=operation,
        subject={
            "image": args.image,
            "source": args.source,
            "target": args.target,
            "variant": args.variant,
        },
    )


def _artifact_from_record(store: EvidenceStore, reference: str) -> Path:
    record_id = store.resolve(reference)
    artifact_root = store.record_path(record_id) / "artifacts"
    entries = sorted(artifact_root.iterdir()) if artifact_root.is_dir() else []
    if len(entries) != 1:
        raise RecordError(f"record reference does not identify one top-level artifact: {reference}")
    return entries[0]


def _input_reference(args: argparse.Namespace, reference: str) -> tuple[Path, str | None]:
    if reference.startswith("path:"):
        path = Path(reference.removeprefix("path:")).expanduser().resolve()
        if not path.exists():
            raise RecordError(f"input path is unavailable: {path}")
        return path, None
    if reference.startswith(("record:", "pin:")):
        store = _store(args)
        record_id = store.resolve(reference)
        return _artifact_from_record(store, reference), record_id
    raise RecordError("run inputs must use path:<path>, record:<id>, or pin:<name>")


def _bindings(args: argparse.Namespace) -> tuple[dict[str, Path], list[str]]:
    values: dict[str, Path] = {}
    dependencies: list[str] = []
    for binding in args.input:
        name, separator, reference = binding.partition("=")
        if not separator or not name or name in values:
            raise RecordError("run inputs must be distinct NAME=REFERENCE bindings")
        values[name], dependency = _input_reference(args, reference)
        if dependency:
            dependencies.append(dependency)
    return values, dependencies


def _run(args: argparse.Namespace) -> object:
    if args.action == "list":
        return {"exploratory": True, "runs": ids("runs")}
    if args.action == "validate":
        definition, path, digest = load("runs", args.definition)
        runs.validate_definition(definition)
        return {
            "definition": definition,
            "exploratory": True,
            "sha256": digest,
            "source": str(path),
        }
    if args.action == "report":
        output = Path(args.output)
        return _with_evidence(
            args,
            kind="run-report",
            method="direct-markdown-report-v1",
            operation=lambda: (runs.report(Path(args.workspace), output), {"report": output}),
            subject={"run": args.workspace},
        )
    if args.action == "resume":
        workspace = Path(args.workspace)
        return _with_evidence(
            args,
            kind="run",
            method="exploratory-run-resume-v1",
            operation=lambda: (runs.resume(workspace), {"run": workspace}),
            subject={"workspace": str(workspace)},
        )
    definition, _, digest = load("runs", args.definition)
    inputs, dependencies = _bindings(args)
    workspace = (
        Path(args.workspace) if args.workspace else _store(args).work / f"run-{uuid.uuid4().hex}"
    )

    def operation() -> tuple[object, dict[str, Path]]:
        return runs.start(definition, inputs, workspace), {"run": workspace}

    response = _with_evidence(
        args,
        kind="run",
        method=f"{definition['workflow']}-v1",
        operation=operation,
        subject={
            "definition_sha256": digest,
            "inputs": {key: _path_identity(value) for key, value in inputs.items()},
        },
        dependencies=dependencies,
    )
    return response


def _evidence(args: argparse.Namespace) -> object:
    store = _store(args)
    if args.action == "list":
        return {"pins": store.list_pins(), "records": store.list_records()}
    if args.action == "show":
        if args.reference.startswith("pin:"):
            name = args.reference.removeprefix("pin:")
            store.resolve(args.reference)
            return read_object(store.pins / f"{name}.json")
        return store.verify_record(store.resolve(args.reference))
    if args.action == "verify":
        return store.verify(args.reference)
    return store.pin(args.reference, args.name)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="hsb")
    root.add_argument("--evidence-root", default=".hsb/evidence", metavar="PATH")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("info")

    data = commands.add_parser("data").add_subparsers(dest="action", required=True)
    data.add_parser("list")
    acquire = data.add_parser("acquire")
    acquire.add_argument("profile")
    acquire.add_argument("output")
    _add_evidence_flags(acquire)
    build = data.add_parser("build")
    build.add_argument("profile")
    build.add_argument("output")
    build.add_argument("--source")
    build.add_argument("--mapping")
    build.add_argument("--source-notes")
    build.add_argument("--land")
    build.add_argument("--minor-islands")
    build.add_argument("--coastline")
    _add_evidence_flags(build)
    verify = data.add_parser("verify")
    verify.add_argument("profile")
    verify.add_argument("bundle")
    _add_evidence_flags(verify)

    target = commands.add_parser("target").add_subparsers(dest="action", required=True)
    target.add_parser("list")
    show = target.add_parser("show")
    show.add_argument("target")
    check = target.add_parser("check")
    check.add_argument("target")
    check.add_argument("--configuration")
    check.add_argument("--cycles", type=int, default=1)
    check.add_argument("--image")
    check.add_argument("--timeout", type=int, default=300)
    check.add_argument("--workload")
    _add_evidence_flags(check)
    prepare = target.add_parser("prepare")
    prepare.add_argument("target")
    prepare.add_argument("--source")
    prepare.add_argument("--image", required=True)
    prepare.add_argument(
        "--variant", choices=("generated", "nasa-power", "era5"), default="generated"
    )
    prepare.add_argument("--build-arg", action="append", default=[])
    _add_evidence_flags(prepare)

    run = commands.add_parser("run").add_subparsers(dest="action", required=True)
    run.add_parser("list")
    validate = run.add_parser("validate")
    validate.add_argument("definition")
    start = run.add_parser("start")
    start.add_argument("definition")
    start.add_argument("--input", action="append", default=[], metavar="NAME=REF")
    start.add_argument("--workspace")
    _add_evidence_flags(start)
    resume = run.add_parser("resume")
    resume.add_argument("workspace")
    _add_evidence_flags(resume)
    report = run.add_parser("report")
    report.add_argument("workspace")
    report.add_argument("output")
    _add_evidence_flags(report)

    evidence = commands.add_parser("evidence").add_subparsers(dest="action", required=True)
    evidence.add_parser("list")
    show_record = evidence.add_parser("show")
    show_record.add_argument("reference")
    verify_record = evidence.add_parser("verify")
    verify_record.add_argument("reference")
    pin = evidence.add_parser("pin")
    pin.add_argument("reference")
    pin.add_argument("--name", required=True)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "info":
            result: Any = {
                "application": "heatstressbench",
                "evidence_default": True,
                "exploratory": True,
                "version": __version__,
            }
        elif args.command == "data":
            result = _data(args)
        elif args.command == "target":
            result = _target(args)
        elif args.command == "run":
            result = _run(args)
        else:
            result = _evidence(args)
        _emit(result)
        return 0
    except (HeatStressBenchError, OSError, ValueError) as error:
        _emit({"error": str(error), "exploratory": True, "type": type(error).__name__})
        return 2

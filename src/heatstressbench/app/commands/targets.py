"""Target inspection, build, and execution command handlers."""

from __future__ import annotations

import argparse
import uuid
from dataclasses import asdict
from pathlib import Path

from heatstressbench.app.analysis.performance import validate_wbgt_performance_output
from heatstressbench.app.commands.common import emit
from heatstressbench.app.results import bind_component_manifest, result_store
from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.service import prepare as prepare_target
from heatstressbench.errors import RecordError
from heatstressbench.framework.execution import (
    container_command,
    remove_tree,
    resolve_image_identity,
    run_process,
    stage_container_input,
)


def target(args: argparse.Namespace) -> int:
    if args.action == "inspect":
        emit(check_target(args.target, args.version))
        return 0
    if args.action == "build":
        emit(
            prepare_target(
                args.target,
                version=args.version,
                source=Path(args.source).resolve() if args.source else None,
                image=args.image,
                build_args=args.build_arg,
            )
        )
        return 0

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
        if args.variant == "decomposition":
            bind_component_manifest(output)
            transport = result_store("csv").verify(
                output,
                workload=staged_workload,
                cycles=args.cycles,
                components_required=True,
            )
        else:
            transport = validate_wbgt_performance_output(
                output, str(target_id), row_count * args.cycles, args.cycles
            )
        result["execution"] = {
            "configuration_sha256": configuration.sha256,
            "image_id": image_id,
            "measurement": asdict(measurement),
            "transport": transport,
        }
        emit(result)
        return 0
    finally:
        remove_tree(workspace)

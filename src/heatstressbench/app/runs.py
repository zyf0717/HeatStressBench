"""Four explicit exploratory application workflows."""

from __future__ import annotations

import json
import random
import shutil
import statistics
from collections.abc import Callable
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from heatstressbench.app.catalog import packaged_path
from heatstressbench.app.registry import Registry
from heatstressbench.app.wbgt.analyses.niosh import (
    analyze_consequences,
    compare_consequences,
    read_workload_identities,
    summarize_consequences,
)
from heatstressbench.app.wbgt.comparison import (
    compare_results,
    read_results,
    summarize_pairwise_results,
)
from heatstressbench.app.wbgt.performance import validate_wbgt_performance_output
from heatstressbench.app.wbgt.realistic import (
    TARGETS,
    project_gridded_realistic_workload,
    project_realistic_workload,
    resolve_harmonized_cohorts,
    validate_gridded_projection_maps,
    validate_projection_maps,
    verify_effective_control_projections,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.execution import (
    common_timeout,
    container_command,
    cyclic_orders,
    run_process,
    stage_container_input,
)
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    safe_relative,
)
from heatstressbench.framework.runs import load_state, require_completed, write_state

Workflow = Callable[[dict[str, object], dict[str, Path], Path], dict[str, object]]
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 20260730


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _target_ids(definition: dict[str, object]) -> tuple[str, str]:
    targets = definition.get("targets", ["left", "right"])
    if (
        not isinstance(targets, list)
        or len(targets) != 2
        or not all(isinstance(item, str) and item for item in targets)
        or targets[0] == targets[1]
    ):
        raise RunError("comparison definition requires two distinct target IDs")
    return targets[0], targets[1]


def _numeric(
    definition: dict[str, object], inputs: dict[str, Path], workspace: Path
) -> dict[str, object]:
    left_id, right_id = _target_ids(definition)
    left = read_results(inputs["left"])
    right = read_results(inputs["right"])
    rows = compare_results(left, right, left_target_id=left_id, right_target_id=right_id)
    return {
        "exploratory": True,
        "kind": "numeric-comparison",
        "rows": [_json_value(asdict(row)) for row in rows],
        "summary": summarize_pairwise_results(
            left, right, left_target_id=left_id, right_target_id=right_id
        ),
        "targets": [left_id, right_id],
    }


def _realistic_dataset(dataset: Path) -> tuple[str, Path]:
    manifest_path = dataset / "manifest.json"
    if not dataset.is_dir() or not manifest_path.is_file():
        raise RunError("realistic comparison requires a dataset bundle")
    try:
        manifest = read_object(manifest_path)
    except RecordError as error:
        raise RunError("realistic dataset manifest is malformed") from error

    schema = manifest.get("schema")
    if isinstance(schema, dict) and schema.get("id") == "hsb-wbgt-realistic-input-v1":
        artifacts = manifest.get("artifacts")
        workload = artifacts.get("workload") if isinstance(artifacts, dict) else None
        relative = workload.get("path") if isinstance(workload, dict) else None
        profile = "nasa-power"
    elif manifest.get("schema_id") == "hsb-wbgt-era5-land-hourly-v1":
        artifacts = manifest.get("artifacts")
        data = (
            [item for item in artifacts if isinstance(item, dict) and item.get("role") == "data"]
            if isinstance(artifacts, list)
            else []
        )
        if len(data) != 1:
            raise RunError("ERA5 dataset must declare exactly one data artifact")
        relative = data[0].get("path")
        profile = "era5"
    else:
        raise RunError("realistic dataset schema is unsupported")

    if not isinstance(relative, str):
        raise RunError("realistic dataset artifact declaration is malformed")
    try:
        root = dataset.resolve()
        declared_path = root / safe_relative(relative)
        workload_path = declared_path.resolve()
    except (OSError, RecordError) as error:
        raise RunError("realistic dataset artifact path is unsafe") from error
    if not workload_path.is_relative_to(root):
        raise RunError("realistic dataset artifact path escapes its bundle")
    if declared_path.is_symlink() or not workload_path.is_file():
        raise RunError("realistic dataset artifact is unavailable")
    return profile, workload_path


def _realistic(
    definition: dict[str, object], inputs: dict[str, Path], workspace: Path
) -> dict[str, object]:
    result = _numeric(definition, inputs, workspace)
    dataset = inputs["dataset"]
    profile, workload = _realistic_dataset(dataset)
    projection_function = (
        project_gridded_realistic_workload if profile == "era5" else project_realistic_workload
    )
    projections: dict[str, Path] = {}
    maps: dict[str, Path] = {}
    projection_records = {}
    for target in TARGETS:
        projections[target] = workspace / "projections" / f"{target}.csv"
        maps[target] = workspace / "projection-maps" / f"{target}.csv"
        projection_records[target] = _json_value(
            asdict(projection_function(workload, projections[target], maps[target], target))
        )
    if profile == "era5":
        validate_gridded_projection_maps(maps)
    else:
        validate_projection_maps(maps)
    configurations = {
        target: packaged_path("configurations", f"{profile}-{target}") for target in TARGETS
    }
    cohorts = resolve_harmonized_cohorts(
        packaged_path("wbgt", f"{profile}-capabilities"), configurations
    )
    verified = verify_effective_control_projections(workload, projections, configurations, cohorts)
    result["kind"] = "realistic-comparison"
    result["dataset"] = str(dataset)
    result["harmonization"] = {
        "cohorts": {name: _json_value(asdict(cohort)) for name, cohort in cohorts.items()},
        "control_value_sha256": verified.value_sha256_by_control,
        "profile": profile,
        "projections": projection_records,
    }
    return result


def _consequence(
    definition: dict[str, object], inputs: dict[str, Path], workspace: Path
) -> dict[str, object]:
    left_id, right_id = _target_ids(definition)
    identities = read_workload_identities(inputs["identities"])
    left = analyze_consequences(
        read_results(inputs["left"]), identities, target_id=left_id, configuration_id="active"
    )
    right = analyze_consequences(
        read_results(inputs["right"]), identities, target_id=right_id, configuration_id="active"
    )
    return {
        "exploratory": True,
        "kind": "consequence-analysis",
        "pairwise": _json_value(
            asdict(
                compare_consequences(left, right, left_target_id=left_id, right_target_id=right_id)
            )
        ),
        "summaries": summarize_consequences(left) + summarize_consequences(right),
        "targets": [left_id, right_id],
    }


def _performance_summary(
    *,
    targets: tuple[str, ...],
    rounds: int,
    observations: list[dict[str, object]],
    logical_evaluations: int,
) -> dict[str, object]:
    schedule = cyclic_orders(targets, rounds)
    expected = [target for order in schedule for target in order]
    actual = [item.get("target") for item in observations]
    durations = [item.get("duration_ns") for item in observations]
    if (
        actual != expected
        or len(durations) != len(expected)
        or any(
            not isinstance(item, int) or isinstance(item, bool) or item <= 0 for item in durations
        )
        or logical_evaluations < 1
    ):
        raise RunError("performance observations do not match the cyclic schedule")
    timing = {}
    for target in targets:
        samples = [
            item["duration_ns"] / 1e9 for item in observations if item.get("target") == target
        ]
        mean = statistics.mean(samples)
        generator = random.Random(BOOTSTRAP_SEED)
        bootstrap = sorted(
            statistics.mean(generator.choice(samples) for _ in samples)
            for _ in range(BOOTSTRAP_RESAMPLES)
        )
        timing[target] = {
            "bootstrap_95_percent": [f"{bootstrap[249]:.9f}", f"{bootstrap[9749]:.9f}"],
            "maximum_seconds": f"{max(samples):.9f}",
            "mean_seconds": f"{mean:.9f}",
            "mean_throughput_evaluations_per_second": f"{logical_evaluations / mean:.6f}",
            "median_seconds": f"{statistics.median(samples):.9f}",
            "minimum_seconds": f"{min(samples):.9f}",
            "samples_seconds": [f"{sample:.9f}" for sample in samples],
        }
    return {
        "exploratory": True,
        "kind": "performance",
        "schedule": [list(order) for order in schedule],
        "timing": timing,
        "uncertainty": (
            f"deterministic {BOOTSTRAP_RESAMPLES}-resample percentile bootstrap of mean; "
            f"seed {BOOTSTRAP_SEED}"
        ),
    }


def _execute_performance(inputs: dict[str, Path], workspace: Path) -> dict[str, object]:
    try:
        plan = json.loads(inputs["plan"].read_text(encoding="utf-8"))
        raw_targets = plan["targets"]
        cycles = int(plan["cycles"])
        input_rows = int(plan["input_rows"])
        rounds = int(plan["rounds"])
        warmup_rounds = int(plan.get("warmup_rounds", 1))
        cpu = plan.get("cpu")
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as error:
        raise RunError("performance plan is malformed") from error
    if (
        plan.get("format_version") != 1
        or not isinstance(raw_targets, list)
        or not raw_targets
        or cycles < 1
        or input_rows < 1
        or rounds < 1
        or warmup_rounds < 0
        or (cpu is not None and (not isinstance(cpu, int) or isinstance(cpu, bool) or cpu < 0))
    ):
        raise RunError("performance plan is invalid")
    targets: dict[str, dict[str, object]] = {}
    plan_root = inputs["plan"].resolve().parent
    for item in raw_targets:
        if not isinstance(item, dict):
            raise RunError("performance target is malformed")
        target_id = item.get("id")
        image = item.get("image")
        relative_config = item.get("run_config")
        if (
            not isinstance(target_id, str)
            or not target_id
            or target_id in targets
            or not isinstance(image, str)
            or not image.startswith("sha256:")
            or not isinstance(relative_config, str)
        ):
            raise RunError("performance target identity is invalid")
        config = (plan_root / safe_relative(relative_config)).resolve()
        if not config.is_relative_to(plan_root) or not config.is_file():
            raise RunError(f"performance configuration is unavailable: {target_id}")
        targets[target_id] = {"config": config, "image": image}
    staged_inputs = workspace / "container-inputs"
    workload = stage_container_input(inputs["workload"], staged_inputs / "workload.csv")
    for target_id, target in targets.items():
        target["config"] = stage_container_input(
            target["config"],
            staged_inputs / f"{target_id}.json",  # type: ignore[arg-type]
        )
    target_ids = tuple(targets)
    progress_path = workspace / "performance-progress.json"
    progress = read_object(progress_path) if progress_path.is_file() else {"records": {}}
    recorded = progress.get("records")
    if not isinstance(recorded, dict):
        raise RunError("performance progress is malformed")

    def invoke(kind: str, ordinal: int, target_id: str, timeout: int) -> dict[str, object]:
        key = f"{kind}:{ordinal}:{target_id}"
        prior = recorded.get(key)
        if isinstance(prior, dict):
            return prior
        output = workspace / "raw" / kind / f"{ordinal:03d}-{target_id}"
        if output.exists():
            shutil.rmtree(output)
        output.mkdir(parents=True, mode=0o777)
        output.chmod(0o777)
        name = f"hsb-{kind[:4]}-{ordinal:03d}-{target_id}"
        target = targets[target_id]
        measurement = run_process(
            container_command(
                image=str(target["image"]),
                workload=workload,
                output=output,
                run_config=target["config"],  # type: ignore[arg-type]
                cycles=cycles,
                name=name,
                cpu=cpu,
            ),
            timeout,
            name,
        )
        record: dict[str, object] = {
            "cleanup_returncode": measurement.cleanup_returncode,
            "duration_ns": measurement.duration_ns,
            "returncode": measurement.returncode,
            "target": target_id,
            "timed_out": measurement.timed_out,
        }
        if measurement.returncode != 0 or measurement.cleanup_returncode not in {None, 0}:
            raise RunError(f"{target_id}: {kind} execution failed: {record}")
        record.update(
            validate_wbgt_performance_output(output, target_id, input_rows * cycles, cycles)
        )
        recorded[key] = record
        atomic_write(progress_path, canonical_json(progress))
        return record

    calibration = [
        invoke("calibration", index, target, 7200) for index, target in enumerate(target_ids, 1)
    ]
    timeout = common_timeout([int(item["duration_ns"]) for item in calibration])
    if warmup_rounds:
        for ordinal, order in enumerate(cyclic_orders(target_ids, warmup_rounds), 1):
            for target in order:
                invoke("warmup", ordinal, target, timeout)
    observations: list[dict[str, object]] = []
    for ordinal, order in enumerate(cyclic_orders(target_ids, rounds), 1):
        for target in order:
            observations.append(invoke("measured", ordinal, target, timeout))
    result = _performance_summary(
        targets=target_ids,
        rounds=rounds,
        observations=observations,
        logical_evaluations=input_rows * cycles,
    )
    result["calibration"] = calibration
    result["timeout_seconds"] = timeout
    result["validation"] = observations
    return result


def _performance(
    definition: dict[str, object], inputs: dict[str, Path], workspace: Path
) -> dict[str, object]:
    if "plan" in inputs:
        return _execute_performance(inputs, workspace)
    try:
        payload = json.loads(inputs["measurements"].read_text(encoding="utf-8"))
        targets = tuple(payload["targets"])
        rounds = int(payload["rounds"])
        observations = payload["observations"]
        logical_evaluations = int(payload.get("logical_evaluations", 1))
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as error:
        raise RunError("performance measurements are malformed") from error
    if (
        not isinstance(observations, list)
        or not observations
        or not all(isinstance(item, dict) for item in observations)
    ):
        raise RunError("performance measurements contain no observations")
    return _performance_summary(
        targets=targets,
        rounds=rounds,
        observations=observations,
        logical_evaluations=logical_evaluations,
    )


WORKFLOWS: dict[str, Workflow] = {
    "consequence-analysis": _consequence,
    "numeric-comparison": _numeric,
    "performance": _performance,
    "realistic-comparison": _realistic,
}
_WORKFLOW_REGISTRY = Registry("workflow", WORKFLOWS)


def validate_definition(definition: dict[str, object]) -> dict[str, object]:
    workflow = definition.get("handler")
    inputs = definition.get("inputs")
    if (
        not isinstance(definition.get("format_version"), int)
        or not isinstance(definition.get("id"), str)
        or workflow not in WORKFLOWS
        or not isinstance(inputs, list)
        or not inputs
        or len(inputs) != len(set(inputs))
        or not all(isinstance(item, str) and item for item in inputs)
    ):
        raise RunError("run definition is invalid")
    return definition


def start(
    definition: dict[str, object], inputs: dict[str, Path], workspace: Path
) -> dict[str, object]:
    validate_definition(definition)
    required = set(definition["inputs"])
    if set(inputs) != required:
        raise RunError(f"run inputs differ; required: {', '.join(sorted(required))}")
    if load_state(workspace) is not None:
        raise RunError(f"run workspace already exists: {workspace}")
    state: dict[str, object] = {
        "completed": False,
        "definition": definition,
        "exploratory": True,
        "inputs": {name: str(path.resolve()) for name, path in sorted(inputs.items())},
        "status": "running",
    }
    write_state(workspace, state)
    try:
        workflow_id = definition.get("handler")
        workflow = _WORKFLOW_REGISTRY.resolve(workflow_id)
        result = workflow(definition, inputs, workspace)
        artifacts = workspace / "artifacts"
        artifacts.mkdir()
        atomic_write(artifacts / "result.json", canonical_json(_json_value(result)))
        state.update({"completed": True, "result": "artifacts/result.json", "status": "succeeded"})
        write_state(workspace, state)
        return state
    except Exception as error:
        state.update({"completed": True, "failure": str(error), "status": "failed"})
        write_state(workspace, state)
        raise


def resume(workspace: Path) -> dict[str, object]:
    state = load_state(workspace)
    if state is None:
        raise RunError(f"run workspace is unavailable: {workspace}")
    if state.get("completed") is True:
        return state
    definition = state.get("definition")
    encoded_inputs = state.get("inputs")
    if not isinstance(definition, dict) or not isinstance(encoded_inputs, dict):
        raise RunError("run state cannot be resumed")
    inputs = {name: Path(value) for name, value in encoded_inputs.items()}
    (workspace / "state.json").unlink()
    return start(definition, inputs, workspace)


def report(workspace: Path, output: Path) -> dict[str, object]:
    state = require_completed(workspace)
    result_path = workspace / str(state.get("result", ""))
    if state.get("status") != "succeeded" or not result_path.is_file():
        raise RunError("a failed run has no derived report")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    summary = result.get(
        "summary", result.get("summaries", result.get("pairwise", result.get("timing", {})))
    )
    markdown = (
        "# Exploratory HeatStressBench report\n\n"
        "This report is exploratory; cross-target agreement is advisory.\n\n"
        f"```json\n{json.dumps(summary, indent=2, sort_keys=True)}\n```\n"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(markdown, encoding="utf-8")
    return {"exploratory": True, "output": str(output), "run": str(workspace)}

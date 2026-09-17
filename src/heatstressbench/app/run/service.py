"""Application service for resolved run execution and lifecycle commands."""

from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

from heatstressbench.app import provenance
from heatstressbench.app.config import load_yaml, resolve_config
from heatstressbench.app.run import engine, lifecycle, resolution
from heatstressbench.app.run import performance as performance_run
from heatstressbench.app.run.common import now, require_audit_workers, valid_image
from heatstressbench.app.run.engine.recovery import restore_dataset
from heatstressbench.app.run.evidence import run_artifacts_cached
from heatstressbench.app.run.manifests import load_bundle_manifest, load_run
from heatstressbench.app.run.state import set_phase, unit_counts
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import remove_tree
from heatstressbench.framework.records import atomic_write, canonical_json, sha256_file


def execute_config(path: Path) -> dict[str, object]:
    """Validate user YAML, resolve all mutable inputs, and execute one run."""

    loaded = load_yaml(path)
    config = resolve_config(loaded)
    output, reservation = resolution.reserve_output(config)
    workspace: Path | None = None
    try:
        workspace = Path(tempfile.mkdtemp(prefix="hsb-run-", dir=config.output_root))
        dataset = resolution.resolve_dataset(config, workspace)
        images = resolution.resolve_images(config, workspace)
        target_order = tuple(target.id for target in config.enabled_targets)
        wind_heights = {target.id: target.wind_height_m for target in config.enabled_targets}
        wind_terrains = {
            target.id: target.wind_terrain
            for target in config.enabled_targets
            if target.wind_terrain is not None
        }
        try:
            if config.purpose == "performance":
                performance = config.performance
                if performance is None:
                    raise RunError("performance configuration is unavailable")
                manifest = performance_run.prepare(
                    dataset.prepared,
                    output,
                    images,
                    target_order=target_order,
                    wind_heights=wind_heights,
                    wind_terrains=wind_terrains,
                    rounds=performance.rounds,
                    warmup_cycles=performance.warmup_cycles,
                    cycles=performance.cycles,
                    cpu=performance.cpu,
                    timeout=config.timeout,
                    maximum_rows_per_shard=engine.DEFAULT_MAXIMUM_ROWS_PER_SHARD,
                    input_bytes=loaded.raw,
                    dataset_availability=dataset.availability,
                    dataset_metadata=dataset.metadata,
                    maximum_workers=config.scheduler.workers,
                    maximum_materializers=config.scheduler.materializers,
                )
                performance_run.execute(output, manifest, dataset.prepared)
            else:
                engine.start(
                    dataset.prepared,
                    output,
                    images,
                    cycles=config.cycles,
                    timeout=config.timeout,
                    maximum_workers=config.scheduler.workers,
                    maximum_materializers=config.scheduler.materializers,
                    parquet={
                        "float_type": config.parquet.float_type,
                        "float_encoding": config.parquet.float_encoding,
                    },
                    target_order=target_order,
                    wind_heights=wind_heights,
                    wind_terrains=wind_terrains,
                    input_bytes=loaded.raw,
                    pairwise=config.pairwise,
                    dataset_availability=dataset.availability,
                    dataset_metadata=dataset.metadata,
                    purpose=config.purpose,
                )
        except BaseException as error:
            try:
                lifecycle.write_failure_bundle(output)
            except Exception as bundle_error:
                error.add_note(f"could not write failure bundle: {bundle_error}")
            raise
        return lifecycle.finalize(output, pairwise=config.pairwise)
    finally:
        if workspace is not None:
            remove_tree(workspace)
        reservation.unlink(missing_ok=True)


def execute_manifest(
    path: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    """Execute an exact rerun from immutable resolved identities."""

    path = path.expanduser().absolute()
    loaded = load_run(path.parent)
    source_root = loaded.root
    if path != source_root / "run-manifest.json":
        raise RunError(f"run manifest is invalid: {path}")
    manifest = loaded.manifest
    provenance.require_execution_source(
        manifest.get("heatstressbench"),
        root=source_root,
        resolver=provenance.resolve_source_identity,
    )
    execution = manifest.get("execution")
    scheduler = manifest.get("scheduler")
    targets = manifest.get("targets")
    dataset_record = manifest.get("dataset")
    reproduction = manifest.get("reproduction")
    analysis = manifest.get("analysis")
    if not all(
        isinstance(value, dict)
        for value in (dataset_record, execution, scheduler, targets, reproduction)
    ):
        raise RunError("resolved rerun manifest is incomplete")
    assert (
        isinstance(dataset_record, dict)
        and isinstance(execution, dict)
        and isinstance(scheduler, dict)
        and isinstance(targets, dict)
    )
    target_order = execution.get("target_order")
    if not isinstance(target_order, list) or not all(
        isinstance(item, str) for item in target_order
    ):
        raise RunError("resolved rerun target order differs")
    wind_heights = execution.get("wind_height_m")
    wind_terrains = execution.get("wind_terrain")
    if not isinstance(wind_heights, dict) or not isinstance(wind_terrains, dict):
        raise RunError("resolved rerun wind configuration differs")
    images = {}
    for target in target_order:
        record = targets.get(target)
        image = record.get("image") if isinstance(record, dict) else None
        if not isinstance(image, dict) or not valid_image(image):
            raise RunError(f"resolved rerun image identity differs: {target}")
        images[target] = image
    input_path = source_root / "input.yaml"
    input_bytes = input_path.read_bytes() if input_path.is_file() else None
    input_record = manifest.get("input")
    if isinstance(input_record, dict) and (
        input_bytes is None or sha256_file(input_path) != input_record.get("sha256")
    ):
        raise RunError("resolved rerun input YAML identity differs")
    output = source_root.with_name(f"{source_root.name}-rerun-{uuid.uuid4().hex[:8]}")
    pairwise = isinstance(analysis, dict) and analysis.get("pairwise") is True
    external_source = resolution.external_dataset_source(source_root, manifest, dataset_source)
    prepared_dataset = restore_dataset(source_root, manifest, None, external_source)
    if manifest.get("purpose") == "performance":
        performance = execution.get("performance")
        workloads = execution.get("workloads")
        if not isinstance(performance, dict) or not isinstance(workloads, dict):
            raise RunError("resolved performance rerun manifest is incomplete")
        policy = performance.get("timeout_policy")
        timeout = (
            int(policy["seconds"])
            if isinstance(policy, dict) and policy.get("kind") == "explicit"
            else None
        )
        rerun_manifest = performance_run.prepare(
            prepared_dataset,
            output,
            images,
            target_order=tuple(target_order),
            wind_heights=wind_heights,
            wind_terrains=wind_terrains,
            rounds=int(performance["rounds"]),
            warmup_cycles=int(performance["warmup_cycles"]),
            cycles=int(execution["cycles"]),
            cpu=performance.get("cpu") if isinstance(performance.get("cpu"), int) else None,
            timeout=timeout,
            maximum_rows_per_shard=engine.DEFAULT_MAXIMUM_ROWS_PER_SHARD,
            input_bytes=input_bytes,
            dataset_availability=str(reproduction["dataset"]),
            expected_targets=targets,
            expected_workloads=workloads,
            dataset_metadata={
                key: dataset_record.get(key)
                for key in ("preset", "preset_sha256", "provider")
                if key in dataset_record
            },
            maximum_workers=int(scheduler.get("maximum_workers", 1)),
            maximum_materializers=int(scheduler.get("maximum_materializers", 1)),
        )
        performance_run.execute(output, rerun_manifest, prepared_dataset)
        return lifecycle.finalize(output, pairwise=False)
    engine.start(
        prepared_dataset,
        output,
        images,
        cycles=int(execution["cycles"]),
        timeout=int(execution["timeout_seconds"]),
        maximum_rows_per_shard=int(execution["maximum_rows_per_shard"]),
        maximum_workers=int(scheduler["maximum_workers"]),
        maximum_materializers=int(scheduler["maximum_materializers"]),
        parquet=execution.get("parquet"),
        target_order=tuple(target_order),
        wind_heights=wind_heights,
        wind_terrains=wind_terrains,
        input_bytes=input_bytes,
        pairwise=pairwise,
        dataset_availability=str(reproduction["dataset"]),
        expected_targets=targets,
        dataset_metadata={
            key: dataset_record.get(key)
            for key in ("preset", "preset_sha256", "provider")
            if key in dataset_record
        },
        purpose=str(manifest["purpose"]),
    )
    return lifecycle.finalize(output, pairwise=pairwise)


def execute(
    path: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    if path.name == "run-manifest.json":
        return execute_manifest(path, dataset_source=dataset_source)
    if dataset_source is not None:
        raise RunError("--dataset-source is supported only for manifest reruns")
    return execute_config(path)


def resume_run(
    root: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    loaded = load_run(root)
    root = loaded.root
    manifest = loaded.manifest
    existing_state = loaded.state
    completed = (root / "bundle-manifest.json").exists() and existing_state.get(
        "phase"
    ) == "succeeded"
    if completed and (
        manifest.get("purpose") == "performance" or run_artifacts_cached(root, manifest)
    ):
        return {
            "already_completed": True,
            "bundle": load_bundle_manifest(root),
            "contributions": [],
            "manifest": manifest,
            "run": str(root.resolve()),
        }
    provenance.require_execution_source(
        manifest.get("heatstressbench"),
        root=root.resolve(),
        resolver=provenance.resolve_source_identity,
    )
    lifecycle.archive_failure_bundle(root)
    lifecycle.archive_recovery_state(root)
    external_source = resolution.external_dataset_source(root.resolve(), manifest, dataset_source)
    resumed: dict[str, object] = {}
    try:
        if manifest.get("purpose") == "performance":
            performance_run.execute(
                root,
                manifest,
                restore_dataset(root, manifest, None, external_source),
            )
        else:
            resumed = engine.resume(root, external_source=external_source)
    except BaseException as error:
        try:
            lifecycle.write_failure_bundle(root)
        except Exception as bundle_error:
            error.add_note(f"could not write failure bundle: {bundle_error}")
        raise
    analysis = manifest.get("analysis")
    pairwise = isinstance(analysis, dict) and analysis.get("pairwise") is True
    if completed and bool(resumed.get("resumed_execution")):
        lifecycle.archive_recovery_bundle(root)
    return {**lifecycle.finalize(root, pairwise=pairwise), "already_completed": False}


def status(root: Path) -> dict[str, object]:
    loaded = load_run(root)
    root = loaded.root
    manifest = loaded.manifest
    state = loaded.state
    counts = unit_counts(root)
    execution = manifest.get("execution")
    targets = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(execution, dict) or not isinstance(targets, list):
        raise RunError("run execution dimensions differ")
    if manifest.get("purpose") == "performance":
        performance = execution.get("performance")
        if not isinstance(performance, dict):
            raise RunError("performance execution dimensions differ")
        planned = len(targets) * (
            1 + int(performance["warmup_cycles"]) + int(performance["rounds"])
        )
    else:
        shards = execution.get("shard_order")
        if not isinstance(shards, list):
            raise RunError("run execution dimensions differ")
        planned = len(shards) * len(targets)
    recorded = sum(counts.values())
    if recorded > planned:
        raise RunError("run unit count exceeds the execution plan")
    counts = {"planned": planned, "pending": planned - recorded, **counts}
    contribution_root = root / "contribution" / "targets"
    contributions = (
        [str(path.resolve()) for path in sorted(contribution_root.iterdir()) if path.is_dir()]
        if contribution_root.is_dir()
        else []
    )
    return {
        "analysis": state["analysis"],
        "contributions": contributions,
        "execution": state["execution"],
        "manifest": str(root.resolve() / "run-manifest.json"),
        "phase": state["phase"],
        "reproduction": manifest["reproduction"],
        "run": str(root.resolve()),
        "units": counts,
        "verification": state["verification"],
    }


def verify_run(
    root: Path,
    *,
    dataset_source: Path | None = None,
    workers: int | None = None,
) -> dict[str, object]:
    """Force complete result verification and persist evidence when source-pinned."""

    require_audit_workers(workers)
    loaded = load_run(root)
    root = loaded.root
    manifest = loaded.manifest
    try:
        provenance.require_execution_source(
            manifest.get("heatstressbench"),
            root=root,
            resolver=provenance.resolve_source_identity,
        )
    except RunError:
        persist = False
    else:
        persist = True
    external_source = resolution.external_dataset_source(root, manifest, dataset_source)
    result = (
        performance_run.verify(
            root,
            manifest,
            restore_dataset(root, manifest, None, external_source),
            persist=persist,
        )
        if manifest.get("purpose") == "performance"
        else engine.verify(
            root,
            external_source=external_source,
            workers=workers,
            persist=persist,
        )
    )
    return {
        "manifest": result,
        "persisted": persist,
        "run": str(root),
        "status": result.get("status"),
    }


def analyze(root: Path, *, overwrite: bool = False) -> dict[str, object]:
    """Add or retry pairwise analysis without executing targets."""

    loaded = load_run(root, require_verification_succeeded=True)
    root = loaded.root
    manifest = loaded.manifest
    provenance.require_execution_source(
        manifest.get("heatstressbench"),
        root=root,
        resolver=provenance.resolve_source_identity,
    )
    if manifest.get("purpose") not in {"comparison", "decomposition"}:
        raise RunError("pairwise analysis requires a comparison or decomposition run")
    extension_path = root / "analysis" / "manifest.json"
    if extension_path.exists() and not overwrite:
        raise RunError(f"analysis manifest already exists: {extension_path}")
    set_phase(root, "analyzing", section="analysis", status="running")
    try:
        results = lifecycle.run_analyses(
            root,
            manifest,
            pairwise=True,
            overwrite=overwrite,
        )
        artifacts = [
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
            for path in sorted((root / "analysis").rglob("*"))
            if path != extension_path
            if path.is_file() and not path.is_symlink()
        ]
        extension = {
            "artifacts": artifacts,
            "created_at_utc": now(),
            "format_version": 1,
            "manifest_type": "run-analysis",
            "root_bundle_sha256": (
                sha256_file(root / "bundle-manifest.json")
                if (root / "bundle-manifest.json").is_file()
                else None
            ),
            "run_manifest_sha256": sha256_file(root / "run-manifest.json"),
        }
        atomic_write(extension_path, canonical_json(extension))
    except Exception as error:
        set_phase(
            root,
            "failed",
            section="analysis",
            status="failed",
            failure=str(error),
            terminal=True,
        )
        raise
    set_phase(root, "succeeded", section="analysis", status="succeeded", terminal=True)
    return {
        "analysis": results.get("pairwise", results),
        "analyses": results,
        "manifest": str(extension_path),
        "run": str(root),
    }

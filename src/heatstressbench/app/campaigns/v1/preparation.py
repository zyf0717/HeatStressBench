"""Preparation of immutable format-v1 campaign definitions."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from heatstressbench.app.campaigns.common import now, valid_image
from heatstressbench.app.campaigns.timeout import timeout_for_rows
from heatstressbench.app.catalog import load
from heatstressbench.app.data.decomposition import project_decomposition_workload
from heatstressbench.app.wbgt.realistic import (
    TARGETS,
    project_canonical_workload,
    project_gridded_realistic_workload,
    project_realistic_workload,
    validate_canonical_projection_maps,
    validate_gridded_projection_maps,
    validate_projection_maps,
)
from heatstressbench.errors import CampaignError
from heatstressbench.framework.execution import remove_tree
from heatstressbench.framework.records import sha256_file


@dataclass(frozen=True)
class PreparationRuntime:
    """Mutable compatibility seams supplied by the v1 facade."""

    resolve_source_identity: Callable[[], dict[str, str]]
    resolve_bundle: Callable[[Path], Any]
    check_target: Callable[[str], dict[str, object]]
    checkpoint: Callable[[Path, dict[str, object]], None]


def prepare(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    cycles: int,
    timeout: int | None,
    runtime: PreparationRuntime,
) -> dict[str, object]:
    source_identity = runtime.resolve_source_identity()
    if source_identity["source_state"] == "dirty":
        raise CampaignError("HeatStressBench source tree is dirty")
    if output.exists() or output.is_symlink():
        raise CampaignError(f"campaign output already exists: {output}")
    if (
        not isinstance(cycles, int)
        or isinstance(cycles, bool)
        or cycles < 1
        or (
            timeout is not None
            and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1)
        )
    ):
        raise CampaignError("campaign cycles and timeout must be positive")
    if set(images) != set(TARGETS):
        raise CampaignError("campaign image target set differs")
    for target, image in images.items():
        if not valid_image(image):
            raise CampaignError(f"campaign image identity differs: {target}")
    profile, variant, bundle = runtime.resolve_bundle(dataset)
    effective_timeout = timeout_for_rows(bundle.accepted_rows) if timeout is None else timeout
    source = bundle.artifacts.get("data")
    if source is None or not source.is_file():
        raise CampaignError("campaign dataset has no executable data artifact")

    target_records: dict[str, dict[str, object]] = {}
    configurations: dict[str, Path] = {}
    for target in TARGETS:
        checked = runtime.check_target(target)
        recipe = checked["recipe"]
        if not isinstance(recipe, dict):
            raise CampaignError(f"campaign target recipe is malformed: {target}")
        configured = recipe.get("configurations")
        reference = configured.get(variant) if isinstance(configured, dict) else None
        if not isinstance(reference, str):
            raise CampaignError(f"campaign configuration is unavailable: {target}/{variant}")
        configuration, path, digest = load("configurations", reference)
        targets = configuration.get("targets")
        if configuration.get("target_id") != target and not (
            isinstance(targets, dict) and target in targets
        ):
            raise CampaignError(f"campaign configuration does not identify target: {target}")
        configurations[target] = path
        target_records[target] = {
            "attempts": [],
            "configuration": {
                "id": reference,
                "path": f"configurations/{target}.json",
                "sha256": digest,
            },
            "failure": None,
            "image": images[target],
            "projection": None,
            "recipe_sha256": checked["recipe_sha256"],
            "result": None,
            "status": "pending",
            "upstream": checked["upstream"],
        }

    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    try:
        for target in TARGETS:
            destination = output / "configurations" / f"{target}.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(configurations[target], destination)
            destination.chmod(0o444)

        projections: dict[str, Path] = {}
        maps: dict[str, Path] = {}
        projector = (
            project_canonical_workload
            if variant == "generated"
            else project_decomposition_workload
            if variant == "decomposition"
            else project_realistic_workload
            if variant == "nasa-power"
            else project_gridded_realistic_workload
        )
        for target in TARGETS:
            projections[target] = output / "workloads" / f"{target}.csv"
            maps[target] = output / "maps" / f"{target}.csv"
            projected = projector(source, projections[target], maps[target], target)
            if projected.row_count != bundle.accepted_rows:
                raise CampaignError(f"campaign projection row count differs: {target}")
            projections[target].chmod(0o444)
            maps[target].chmod(0o444)
            target_records[target]["projection"] = {
                "map_path": f"maps/{target}.csv",
                "map_sha256": projected.row_map_sha256,
                "policy": f"{variant}-target-projection-v1",
                "row_count": projected.row_count,
                "workload_path": f"workloads/{target}.csv",
                "workload_sha256": projected.input_sha256,
            }
        if variant in {"generated", "decomposition"}:
            validate_canonical_projection_maps(maps)
        elif variant == "nasa-power":
            validate_projection_maps(maps)
        else:
            validate_gridded_projection_maps(maps)

        analysis_artifacts: list[dict[str, str]] = []
        if variant == "decomposition":
            for role in ("design", "design-cases"):
                artifact = bundle.artifacts[role]
                relative = Path("dataset") / artifact.name
                destination = output / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(artifact, destination)
                destination.chmod(0o444)
                analysis_artifacts.append(
                    {"path": relative.as_posix(), "sha256": sha256_file(destination)}
                )

        created = now()
        manifest_path = dataset.resolve() / "manifest.json"
        dataset_record: dict[str, object] = {
            "accepted_rows": bundle.accepted_rows,
            "bundle_id": bundle.bundle_id,
            "classification": bundle.classification,
            "executable_artifact": {
                "path": source.relative_to(bundle.root).as_posix(),
                "sha256": sha256_file(source),
            },
            "manifest_sha256": sha256_file(manifest_path),
            "profile": profile,
            "schema_id": bundle.schema_id,
            "source_path": str(bundle.root),
        }
        if analysis_artifacts:
            dataset_record["analysis_artifacts"] = analysis_artifacts
        campaign: dict[str, object] = {
            "artifacts": [],
            "completed_at_utc": None,
            "created_at_utc": created,
            "dataset": dataset_record,
            "execution": {
                "cycles": cycles,
                "target_order": list(TARGETS),
                "timeout_seconds": effective_timeout,
            },
            "exploratory": True,
            "format_version": 1,
            "heatstressbench": source_identity,
            "id": f"campaign-{uuid.uuid4().hex}",
            "status": "running",
            "targets": target_records,
            "updated_at_utc": created,
        }
        runtime.checkpoint(output, campaign)
        return campaign
    except BaseException:
        remove_tree(output)
        raise

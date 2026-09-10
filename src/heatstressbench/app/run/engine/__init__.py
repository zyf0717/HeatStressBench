"""Provider-neutral run engine public facade."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app.contracts import RunPurpose
from heatstressbench.app.data.sharded import PreparedDataset
from heatstressbench.app.run.common import require_audit_workers
from heatstressbench.app.run.engine.execution import execute
from heatstressbench.app.run.engine.planning import (
    DEFAULT_MAXIMUM_MATERIALIZERS,
    DEFAULT_MAXIMUM_ROWS_PER_SHARD,
    DEFAULT_MAXIMUM_WORKERS,
    TARGETS,
)
from heatstressbench.app.run.engine.planning import (
    MANIFEST_VERSION as MANIFEST_VERSION,
)
from heatstressbench.app.run.engine.preparation import prepare
from heatstressbench.app.run.engine.recovery import (
    load_manifest,
    restore_dataset,
)
from heatstressbench.app.run.engine.recovery import (
    resume as resume_prepared,
)
from heatstressbench.app.run.engine.validation import verify_prepared
from heatstressbench.errors import RunError


def start(
    dataset: PreparedDataset,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None = None,
    maximum_rows_per_shard: int = DEFAULT_MAXIMUM_ROWS_PER_SHARD,
    maximum_workers: int = DEFAULT_MAXIMUM_WORKERS,
    maximum_materializers: int = DEFAULT_MAXIMUM_MATERIALIZERS,
    diagnostics: bool = False,
    parquet: object | None = None,
    target_order: tuple[str, ...] = TARGETS,
    wind_heights: dict[str, int] | None = None,
    wind_terrains: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    pairwise: bool = False,
    dataset_availability: str | None = None,
    expected_targets: dict[str, object] | None = None,
    dataset_metadata: dict[str, object] | None = None,
    purpose: RunPurpose = "comparison",
) -> dict[str, object]:
    if not isinstance(dataset, PreparedDataset):
        raise RunError("run execution requires a prepared dataset")
    run, prepared, shards = prepare(
        dataset,
        output.absolute(),
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=maximum_rows_per_shard,
        maximum_workers=maximum_workers,
        maximum_materializers=maximum_materializers,
        diagnostics=diagnostics,
        parquet=parquet,
        target_order=target_order,
        wind_heights=wind_heights,
        wind_terrains=wind_terrains,
        input_bytes=input_bytes,
        pairwise=pairwise,
        dataset_availability=dataset_availability,
        expected_targets=expected_targets,
        dataset_metadata=dataset_metadata,
        purpose=purpose,
    )
    return execute(output.absolute(), run, prepared, shards)


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    external_source: Path | None = None,
) -> dict[str, object]:
    return resume_prepared(root, dataset=dataset, external_source=external_source)


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    external_source: Path | None = None,
    workers: int | None = None,
    persist: bool = True,
) -> dict[str, object]:
    require_audit_workers(workers)
    root = root.resolve()
    run = load_manifest(root, terminal=True)
    return verify_prepared(
        root,
        restore_dataset(root, run, dataset, external_source),
        workers=workers,
        persist=persist,
    )

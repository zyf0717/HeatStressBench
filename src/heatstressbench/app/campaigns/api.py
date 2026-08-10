"""Public campaign lifecycle dispatch across manifest format versions."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from heatstressbench.app.campaigns.common import format_version


def start(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None = None,
    maximum_rows_per_shard: int | None = None,
    maximum_workers: int | None = None,
    maximum_materializers: int | None = None,
    verification_workers: int | None = None,
    diagnostics: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
    target_order: tuple[str, ...] | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns import v1, v2
    from heatstressbench.app.data.sharded import adapter_for_manifest

    if adapter_for_manifest(dataset.resolve() / "manifest.json") is not None:
        return v2.start(
            dataset,
            output,
            images,
            cycles=cycles,
            timeout=timeout,
            maximum_rows_per_shard=(
                v2.DEFAULT_MAXIMUM_ROWS_PER_SHARD
                if maximum_rows_per_shard is None
                else maximum_rows_per_shard
            ),
            maximum_workers=(
                v2.DEFAULT_MAXIMUM_WORKERS if maximum_workers is None else maximum_workers
            ),
            maximum_materializers=(
                v2.DEFAULT_MAXIMUM_MATERIALIZERS
                if maximum_materializers is None
                else maximum_materializers
            ),
            verification_workers=(
                v2.DEFAULT_VERIFICATION_WORKERS
                if verification_workers is None
                else verification_workers
            ),
            diagnostics=diagnostics,
            date_from=date_from,
            date_to=date_to,
            target_order=v1.TARGETS if target_order is None else target_order,
        )
    return v1.start(
        dataset,
        output,
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=maximum_rows_per_shard,
        maximum_workers=maximum_workers,
        maximum_materializers=maximum_materializers,
        verification_workers=verification_workers,
        diagnostics=diagnostics,
        date_from=date_from,
        date_to=date_to,
        target_order=target_order,
    )


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns import v1, v2

    if format_version(root) == 2:
        return v2.resume(
            root,
            dataset=dataset,
            verification_workers=(
                v2.DEFAULT_VERIFICATION_WORKERS
                if verification_workers is None
                else verification_workers
            ),
        )
    return v1.resume(root, dataset=dataset, verification_workers=verification_workers)


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns import v1, v2

    if format_version(root) == 2:
        return v2.verify(
            root,
            dataset=dataset,
            verification_workers=(
                v2.DEFAULT_VERIFICATION_WORKERS
                if verification_workers is None
                else verification_workers
            ),
        )
    return v1.verify(root, dataset=dataset, verification_workers=verification_workers)

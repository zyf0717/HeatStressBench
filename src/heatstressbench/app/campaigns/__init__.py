"""Stable campaign API with versioned format implementations."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from heatstressbench.app.campaigns import v1
from heatstressbench.app.campaigns.common import (
    resolve_images as _resolve_images,
)
from heatstressbench.app.campaigns.common import resolve_targets as resolve_targets
from heatstressbench.app.campaigns.common import valid_image, valid_platform
from heatstressbench.app.campaigns.v1 import TARGETS
from heatstressbench.errors import ExecutionError as ExecutionError

CAMPAIGN_FILENAME = v1.CAMPAIGN_FILENAME
SHA256 = v1.SHA256
_valid_image = valid_image
_valid_platform = valid_platform

# Compatibility hooks for callers and tests that historically patched the
# monolithic campaign module. Versioned implementations do not import this
# facade, so the dependency flow remains one-way.
CampaignError = v1.CampaignError
RecordError = v1.RecordError
check_target = v1.check_target
inspect_image = v1.inspect_image
resolve_source_identity = v1.resolve_source_identity
run_process = v1.run_process
wbgt_bundle = v1.wbgt_bundle


def _sync_v1_compatibility_hooks() -> None:
    v1.check_target = check_target
    v1.inspect_image = inspect_image
    v1.resolve_source_identity = resolve_source_identity
    v1.run_process = run_process
    v1.wbgt_bundle = wbgt_bundle


def resolve_images(
    values: list[str],
    resolver: Any = None,
    *,
    targets: tuple[str, ...] = TARGETS,
) -> dict[str, dict[str, object]]:
    return _resolve_images(
        values,
        inspect_image if resolver is None else resolver,
        targets=targets,
    )


def _prepare_campaign(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    cycles: int,
    timeout: int | None,
) -> dict[str, object]:
    _sync_v1_compatibility_hooks()
    return v1._prepare_campaign(dataset, output, images, cycles, timeout)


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
    from heatstressbench.app.campaigns.api import start as dispatch

    _sync_v1_compatibility_hooks()
    return dispatch(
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
    from heatstressbench.app.campaigns.api import resume as dispatch

    _sync_v1_compatibility_hooks()
    return dispatch(root, dataset=dataset, verification_workers=verification_workers)


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.api import verify as dispatch

    _sync_v1_compatibility_hooks()
    return dispatch(root, dataset=dataset, verification_workers=verification_workers)


_result_identity = v1._result_identity


def __getattr__(name: str) -> Any:
    """Preserve private v1 imports during the package-layout transition."""
    return getattr(v1, name)

"""Public campaign lifecycle dispatch across manifest format versions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import ModuleType

from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.records import read_object


@dataclass(frozen=True, slots=True)
class CampaignHandler:
    """One explicit campaign implementation selected by a manifest."""

    id: str
    module: ModuleType


def _handlers() -> dict[str, CampaignHandler]:
    from heatstressbench.app.campaigns import engine

    return {
        "campaign": CampaignHandler("campaign", engine),
    }


def _handler(handler_id: object) -> CampaignHandler:
    handlers = _handlers()
    if not isinstance(handler_id, str) or handler_id not in handlers:
        raise CampaignError(f"unknown campaign handler: {handler_id}")
    return handlers[handler_id]


def _recorded_handler(root: Path) -> CampaignHandler:
    try:
        campaign = read_object(root.resolve() / "campaign.json")
    except RecordError as error:
        raise CampaignError(f"campaign manifest is invalid: {root}") from error
    handler_id = campaign.get("handler")
    return _handler(handler_id)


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
    try:
        dataset_manifest = read_object(dataset.resolve() / "manifest.json")
    except RecordError:
        dataset_manifest = {}
    handler_id = dataset_manifest.get("campaign_handler")
    if handler_id is None:
        handler_id = "campaign"
    backend = _handler(handler_id).module
    return backend.start(
        dataset,
        output,
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=(
            backend.DEFAULT_MAXIMUM_ROWS_PER_SHARD
            if maximum_rows_per_shard is None
            else maximum_rows_per_shard
        ),
        maximum_workers=(
            backend.DEFAULT_MAXIMUM_WORKERS if maximum_workers is None else maximum_workers
        ),
        maximum_materializers=(
            backend.DEFAULT_MAXIMUM_MATERIALIZERS
            if maximum_materializers is None
            else maximum_materializers
        ),
        verification_workers=(
            backend.DEFAULT_VERIFICATION_WORKERS
            if verification_workers is None
            else verification_workers
        ),
        diagnostics=diagnostics,
        date_from=date_from,
        date_to=date_to,
        target_order=backend.TARGETS if target_order is None else target_order,
    )


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    backend = _recorded_handler(root).module
    return backend.resume(
        root,
        dataset=dataset,
        verification_workers=(
            backend.DEFAULT_VERIFICATION_WORKERS
            if verification_workers is None
            else verification_workers
        ),
    )


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    backend = _recorded_handler(root).module
    return backend.verify(
        root,
        dataset=dataset,
        verification_workers=(
            backend.DEFAULT_VERIFICATION_WORKERS
            if verification_workers is None
            else verification_workers
        ),
    )

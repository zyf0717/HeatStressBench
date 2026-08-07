"""Shared campaign definition and manifest infrastructure."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from heatstressbench.app.provenance import resolve_source_identity
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError
from heatstressbench.framework.execution import inspect_image
from heatstressbench.framework.records import atomic_write, canonical_json

CAMPAIGN_FILENAME = "campaign.json"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
PLATFORM_VALUE = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_platform(value: object) -> bool:
    return (
        isinstance(value, dict)
        and {"architecture", "os", "variant"} <= set(value)
        and isinstance(value.get("os"), str)
        and PLATFORM_VALUE.fullmatch(str(value["os"])) is not None
        and isinstance(value.get("architecture"), str)
        and PLATFORM_VALUE.fullmatch(str(value["architecture"])) is not None
        and (
            value.get("variant") is None
            or (
                isinstance(value["variant"], str)
                and PLATFORM_VALUE.fullmatch(str(value["variant"])) is not None
            )
        )
    )


def valid_image(value: object) -> bool:
    return (
        isinstance(value, dict)
        and {"platform", "reference", "resolved_id"} <= set(value)
        and isinstance(value.get("reference"), str)
        and bool(value["reference"])
        and IMAGE_ID.fullmatch(str(value.get("resolved_id"))) is not None
        and valid_platform(value.get("platform"))
    )


def resolve_images(
    values: list[str],
    resolver: Callable[[str], dict[str, object]] = inspect_image,
    *,
    targets: tuple[str, ...] = TARGETS,
) -> dict[str, dict[str, object]]:
    references: dict[str, str] = {}
    for value in values:
        target, separator, reference = value.partition("=")
        if not separator or not target or not reference or target in references:
            raise CampaignError("campaign images must be distinct TARGET=IMAGE mappings")
        references[target] = reference
    if set(references) != set(targets):
        raise CampaignError("campaign image mappings must identify every selected target")
    resolved = {}
    for target in targets:
        image = resolver(references[target])
        if not valid_image(image) or image["reference"] != references[target]:
            raise CampaignError(f"campaign image identity differs: {target}")
        resolved[target] = image
    return resolved


def resolve_targets(values: list[str] | None) -> tuple[str, ...]:
    if values is None:
        return TARGETS
    if not values or len(values) != len(set(values)) or not set(values).issubset(TARGETS):
        raise CampaignError("campaign targets must be distinct packaged target IDs")
    return tuple(values)


def write_manifest(path: Path, value: dict[str, object]) -> None:
    atomic_write(path, canonical_json(value))


def audit_source(
    campaign: dict[str, object],
    resolver: Callable[[], dict[str, str]] = resolve_source_identity,
) -> list[dict[str, object]]:
    """Return advisory source-provenance findings for a campaign."""

    stored = campaign.get("heatstressbench")
    if not isinstance(stored, dict):
        return [{"code": "source-metadata-missing", "severity": "warning"}]
    try:
        current = resolver()
    except CampaignError as error:
        return [
            {
                "code": "current-source-unavailable",
                "detail": str(error),
                "severity": "warning",
            }
        ]
    differing = [
        field
        for field in ("version", "git_commit", "source_state")
        if current.get(field) != stored.get(field)
    ]
    return (
        [
            {
                "code": "source-identity-differs",
                "fields": differing,
                "severity": "warning",
            }
        ]
        if differing
        else []
    )

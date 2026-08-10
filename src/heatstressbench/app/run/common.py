"""Shared run definition and manifest infrastructure."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from heatstressbench.app.provenance import resolve_source_identity
from heatstressbench.errors import RunError
from heatstressbench.framework.records import atomic_write, canonical_json

IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


def valid_reproduction(value: object) -> bool:
    """Return whether a run makes only the supported component-level claims."""

    return (
        isinstance(value, dict)
        and set(value) == {"dataset", "format_version", "runtime_images", "upstream_sources"}
        and value.get("format_version") == 1
        and value.get("dataset")
        in {"bundled", "external-content-addressed", "external-source-required"}
        and value.get("runtime_images") == "external-content-addressed"
        and value.get("upstream_sources") == "external-identified"
    )


PLATFORM_VALUE = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def require_audit_workers(value: int | None) -> None:
    if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
        raise RunError("verification workers must be positive")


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


def write_manifest(path: Path, value: dict[str, object]) -> None:
    atomic_write(path, canonical_json(value))
    path.chmod(0o444)


def audit_source(
    run: dict[str, object],
    resolver: Callable[[], dict[str, str]] = resolve_source_identity,
) -> list[dict[str, object]]:
    """Return advisory source-provenance findings for a run."""

    stored = run.get("heatstressbench")
    if not isinstance(stored, dict):
        return [{"code": "source-metadata-missing", "severity": "warning"}]
    try:
        current = resolver()
    except RunError as error:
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

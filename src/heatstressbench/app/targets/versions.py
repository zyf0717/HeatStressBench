"""Versioned target catalogue loading and optimistic package resolution."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from packaging.version import InvalidVersion, Version

from heatstressbench.app.catalog import load
from heatstressbench.errors import RecordError, TargetError
from heatstressbench.framework.records import canonical_json, sha256_bytes, sha256_file

PACKAGE_MODES = {
    "julia-general-exact-version",
    "pypi-exact-version",
    "r-cran-exact-version-verify-source",
}
JULIA_VERSION = re.compile(
    r"[0-9]+(?:\.[0-9]+){2}"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z"
)
CRAN_VERSION = re.compile(r"[0-9]+(?:[.-][0-9]+)+\Z")


@dataclass(frozen=True, slots=True)
class TargetVersion:
    target: str
    requested: str
    resolved: str
    support: str
    recipe: dict[str, Any]
    catalogue_path: Path
    catalogue_sha256: str
    entry_sha256: str | None
    adapter_profile: str
    tested: tuple[dict[str, str], ...]


def _catalogue(target: str) -> tuple[dict[str, Any], Path, str, dict[str, Any]]:
    recipe, recipe_path, _ = load("targets", target)
    path = recipe_path.parent / "versions.yaml"
    try:
        raw = path.read_bytes()
        value = yaml.safe_load(raw)
    except (OSError, yaml.YAMLError) as error:
        raise TargetError(f"target version catalogue is unreadable: {target}") from error
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 2
        or not isinstance(value.get("default"), str)
        or not isinstance(value.get("versions"), dict)
        or value["default"] not in value["versions"]
    ):
        raise TargetError(f"target version catalogue is invalid: {target}")
    return value, path, sha256_file(path), recipe


def default_version(target: str) -> str:
    """Return the concise selector emitted in user configuration."""

    value, _, _, _ = _catalogue(target)
    return str(value["default"])


def listed_versions(target: str) -> tuple[str, ...]:
    value, _, _, _ = _catalogue(target)
    return tuple(str(item) for item in value["versions"])


def _tested(entry: dict[str, Any]) -> tuple[dict[str, str], ...]:
    value = entry.get("tested", [])
    if not isinstance(value, list):
        raise TargetError("target version tested coverage is invalid")
    result: list[dict[str, str]] = []
    identities: set[tuple[str, str]] = set()
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"dataset", "mode"}
            or not isinstance(item.get("dataset"), str)
            or not item["dataset"]
            or item.get("mode") not in {"comparison", "performance"}
        ):
            raise TargetError("target version tested coverage is invalid")
        identity = (str(item["dataset"]), str(item["mode"]))
        if identity[0] != "csv":
            try:
                load("presets", identity[0])
            except RecordError as error:
                raise TargetError("target version tested coverage is invalid") from error
        if identity in identities:
            raise TargetError("target version tested coverage is invalid")
        identities.add(identity)
        result.append({"dataset": identity[0], "mode": identity[1]})
    return tuple(result)


def _valid_package_version(acquisition_mode: object, value: str) -> bool:
    if acquisition_mode == "pypi-exact-version":
        if not value.isascii() or any(character.isspace() for character in value):
            return False
        try:
            Version(value)
        except InvalidVersion:
            return False
        return True
    if acquisition_mode == "julia-general-exact-version":
        return JULIA_VERSION.fullmatch(value) is not None
    if acquisition_mode == "r-cran-exact-version-verify-source":
        return CRAN_VERSION.fullmatch(value) is not None
    return False


def resolve_version(
    target: str,
    requested: str | None = None,
    *,
    provider: str | None = None,
    mode: str | None = None,
    preset: str | None = None,
) -> TargetVersion:
    """Resolve a tested entry or one optimistic package-manager version."""

    catalogue, path, catalogue_digest, base_recipe = _catalogue(target)
    selector = str(catalogue["default"]) if requested is None else requested
    entries = catalogue["versions"]
    assert isinstance(entries, dict)
    entry = entries.get(selector)
    acquisition = base_recipe.get("acquisition")
    acquisition_mode = acquisition.get("mode") if isinstance(acquisition, dict) else None
    if entry is None:
        if acquisition_mode not in PACKAGE_MODES or not _valid_package_version(
            acquisition_mode, selector
        ):
            raise TargetError(f"target version is not resolvable: {target}/{selector}")
        revision = {"version": selector}
        tested = ()
        support = "untested-version"
        entry_digest = None
        overrides: dict[str, Any] = {}
        default_entry = entries[catalogue["default"]]
        if not isinstance(default_entry, dict):
            raise TargetError(f"target default version entry is invalid: {target}")
        adapter_profile = default_entry.get("adapter_profile")
    else:
        if not isinstance(entry, dict) or not isinstance(entry.get("revision"), dict):
            raise TargetError(f"target version entry is invalid: {target}/{selector}")
        revision = copy.deepcopy(entry["revision"])
        tested = _tested(entry)
        support = "tested"
        if (
            provider is not None
            and mode is not None
            and not any(
                claim["dataset"] == (preset or provider) and claim["mode"] == mode
                for claim in tested
            )
        ):
            support = "untested-combination"
        entry_digest = sha256_bytes(canonical_json(entry))
        overrides = entry.get("acquisition", {})
        if not isinstance(overrides, dict):
            raise TargetError(f"target version acquisition is invalid: {target}/{selector}")
        adapter_profile = entry.get("adapter_profile")
    if not isinstance(adapter_profile, str) or not adapter_profile:
        raise TargetError(f"target version adapter profile is invalid: {target}/{selector}")
    recipe = copy.deepcopy(base_recipe)
    recipe["revision"] = revision
    effective_acquisition = recipe.get("acquisition")
    if not isinstance(effective_acquisition, dict):
        raise TargetError(f"target acquisition is invalid: {target}")
    effective_acquisition.update(copy.deepcopy(overrides))
    resolved = revision.get("version") or revision.get("commit") or revision.get("file_sha256")
    if not isinstance(resolved, str) or not resolved:
        raise TargetError(f"target version identity is invalid: {target}/{selector}")
    return TargetVersion(
        target,
        selector,
        resolved,
        support,
        recipe,
        path,
        catalogue_digest,
        entry_digest,
        adapter_profile,
        tested,
    )

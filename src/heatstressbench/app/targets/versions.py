"""Versioned target catalogue loading and optimistic package resolution."""

from __future__ import annotations

import copy
import json
import re
import urllib.error
import urllib.parse
import urllib.request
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
SHA1 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")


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
    tested: dict[str, tuple[str, ...]]
    source: dict[str, str] | None


def portable_source_identity(recipe: dict[str, Any]) -> dict[str, str]:
    """Return the platform-neutral source identity for one catalogued target."""

    acquisition = recipe.get("acquisition")
    revision = recipe.get("revision")
    if not isinstance(acquisition, dict) or not isinstance(revision, dict):
        raise TargetError("target portable source identity is invalid")
    mode = acquisition.get("mode")

    def required(mapping: dict[str, Any], field: str, pattern: re.Pattern[str]) -> str:
        value = mapping.get(field)
        if not isinstance(value, str) or pattern.fullmatch(value) is None:
            raise TargetError("target portable source identity is invalid")
        return value

    if mode in {"git-exact-commit", "r-github-exact-commit"}:
        return {
            "commit": required(revision, "commit", SHA1),
            "kind": "git-tree",
            "tree_sha1": required(revision, "source_tree", SHA1),
        }
    if mode == "julia-general-exact-version":
        return {
            "git_tree_sha1": required(revision, "git_tree_sha1", SHA1),
            "kind": "julia-git-tree",
        }
    if mode in {
        "pypi-exact-version",
        "r-cran-exact-version-verify-source",
        "r-source-archive-exact-version",
    }:
        result = {
            "kind": "source-distribution",
            "sha256": required(acquisition, "source_sha256", SHA256),
        }
        source_url = acquisition.get("source_url")
        if mode in {"pypi-exact-version", "r-source-archive-exact-version"} and (
            not isinstance(source_url, str)
            or not source_url.startswith("https://")
            or any(character in source_url for character in ("'", '"', "\n", "\r"))
        ):
            raise TargetError("target portable source identity is invalid")
        if isinstance(source_url, str):
            result["url"] = source_url
        return result
    if mode == "git-fetch-exact-commit-verify-single-blob":
        path = revision.get("path")
        if not isinstance(path, str) or not path:
            raise TargetError("target portable source identity is invalid")
        return {
            "commit": required(revision, "commit", SHA1),
            "git_blob": required(revision, "git_blob", SHA1),
            "kind": "source-file",
            "path": path,
            "sha256": required(revision, "file_sha256", SHA256),
            "tree_sha1": required(revision, "source_tree", SHA1),
        }
    raise TargetError("target portable source identity is invalid")


def pypi_source_identity(package: str, version: str) -> dict[str, str]:
    """Resolve one exact PyPI sdist and its registry-published SHA-256."""

    url = (
        "https://pypi.org/pypi/"
        f"{urllib.parse.quote(package, safe='')}/{urllib.parse.quote(version, safe='')}/json"
    )
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            value = json.load(response)
    except (OSError, ValueError, urllib.error.URLError) as error:
        raise TargetError(
            f"target version is unavailable from PyPI: {package} {version}"
        ) from error
    urls = value.get("urls") if isinstance(value, dict) else None
    candidates = (
        [item for item in urls if isinstance(item, dict) and item.get("packagetype") == "sdist"]
        if isinstance(urls, list)
        else []
    )
    if len(candidates) != 1:
        raise TargetError(f"target version has no unique PyPI sdist: {package} {version}")
    candidate = candidates[0]
    digests = candidate.get("digests")
    source_url = candidate.get("url")
    filename = candidate.get("filename")
    digest = digests.get("sha256") if isinstance(digests, dict) else None
    if (
        not isinstance(filename, str)
        or not filename
        or not isinstance(source_url, str)
        or not source_url.startswith("https://files.pythonhosted.org/")
        or not isinstance(digest, str)
        or SHA256.fullmatch(digest) is None
    ):
        raise TargetError(f"target PyPI source identity is invalid: {package} {version}")
    return {"filename": filename, "sha256": digest, "url": source_url}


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
        or value.get("schema_version") != 3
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


def _tested(entry: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    value = entry.get("tested", {})
    if not isinstance(value, dict) or set(value) != {"datasets", "purposes"}:
        raise TargetError("target version tested coverage is invalid")
    datasets = value["datasets"]
    purposes = value["purposes"]
    if (
        not isinstance(datasets, list)
        or not datasets
        or not all(isinstance(item, str) and item for item in datasets)
        or len(set(datasets)) != len(datasets)
        or not isinstance(purposes, list)
        or not purposes
        or not all(item in {"comparison", "decomposition", "performance"} for item in purposes)
        or len(set(purposes)) != len(purposes)
    ):
        raise TargetError("target version tested coverage is invalid")
    for dataset in datasets:
        if dataset != "csv":
            try:
                load("presets", dataset)
            except RecordError as error:
                raise TargetError("target version tested coverage is invalid") from error
    return {"datasets": tuple(datasets), "purposes": tuple(purposes)}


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
    purpose: str | None = None,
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
        tested = {"datasets": (), "purposes": ()}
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
            and purpose is not None
            and (
                (preset or provider) not in tested["datasets"] or purpose not in tested["purposes"]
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
    source = portable_source_identity(recipe) if entry is not None else None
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
        source,
    )

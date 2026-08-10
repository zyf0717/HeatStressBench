"""HeatStressBench application source provenance."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

from heatstressbench.errors import RunError
from heatstressbench.framework.records import sha256_bytes, sha256_file

GIT_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
SOURCE_STATES = {"clean", "dirty", "unknown"}
SOURCES = {"environment", "git", "unavailable"}
_UNAVAILABLE = "HeatStressBench source revision is unavailable"


def _version() -> str:
    try:
        return metadata.version("heatstressbench")
    except metadata.PackageNotFoundError:
        from heatstressbench import __version__

        return __version__


def _identity(commit: str, state: str, source: str) -> dict[str, str]:
    version = _version()
    if (
        not version
        or GIT_COMMIT.fullmatch(commit) is None
        or state not in SOURCE_STATES
        or source not in SOURCES
    ):
        raise RunError(_UNAVAILABLE)
    return {
        "version": version,
        "git_commit": commit,
        "source_state": state,
        "source": source,
    }


def resolve_source_identity() -> dict[str, str]:
    """Resolve the installed version and current checkout revision."""

    commit = os.environ.get("HEATSTRESSBENCH_GIT_COMMIT")
    if commit is not None:
        return _identity(
            commit,
            os.environ.get("HEATSTRESSBENCH_SOURCE_STATE", ""),
            "environment",
        )

    try:
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if revision.returncode or GIT_COMMIT.fullmatch(revision.stdout.strip()) is None:
            raise RunError(_UNAVAILABLE)
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as error:
        raise RunError(_UNAVAILABLE) from error
    if status.returncode:
        raise RunError(_UNAVAILABLE)
    state = "dirty" if status.stdout else "clean"
    return _identity(revision.stdout.strip(), state, "git")


def validate_source_identity(value: object) -> bool:
    """Return whether a manifest contains usable informational provenance."""

    return (
        isinstance(value, dict)
        and {"git_commit", "source", "source_state", "version"} <= set(value)
        and isinstance(value.get("version"), str)
        and bool(value["version"])
        and (
            value.get("git_commit") is None
            or (
                isinstance(value.get("git_commit"), str)
                and GIT_COMMIT.fullmatch(str(value["git_commit"])) is not None
            )
        )
        and isinstance(value.get("source_state"), str)
        and value.get("source_state") in SOURCE_STATES
        and isinstance(value.get("source"), str)
        and value.get("source") in SOURCES
    )


def capture_source_identity(
    resolver: Callable[[], dict[str, str]] = resolve_source_identity,
) -> dict[str, object]:
    """Capture provenance without turning unavailable Git metadata into a gate."""

    try:
        return resolver()
    except RunError:
        return {
            "git_commit": None,
            "source": "unavailable",
            "source_state": "unknown",
            "version": _version(),
        }


def capture_dirty_patch(identity: dict[str, object], root: Path) -> dict[str, object]:
    """Persist the exact working-tree patch when source provenance is dirty."""

    if identity.get("source_state") != "dirty" or identity.get("source") != "git":
        return identity
    patch = dirty_patch_bytes()
    path = root / "diagnostics" / "source.patch"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(patch)
    path.chmod(0o444)
    return {
        **identity,
        "patch": {
            "path": "diagnostics/source.patch",
            "sha256": sha256_file(path),
        },
    }


def dirty_patch_bytes() -> bytes:
    """Return the canonical binary-capable patch for executable source changes."""

    try:
        result = subprocess.run(
            ["git", "diff", "--binary", "--no-ext-diff", "HEAD"],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as error:
        raise RunError("dirty source patch could not be captured") from error
    if result.returncode:
        raise RunError("dirty source patch could not be captured")
    patch = bytearray(result.stdout)
    try:
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            check=False,
            capture_output=True,
            timeout=10,
        )
        if untracked.returncode:
            raise RunError("dirty source patch could not inventory untracked files")
        for raw in untracked.stdout.split(b"\0"):
            if not raw:
                continue
            relative = raw.decode("utf-8")
            if not (relative.startswith("src/") or relative == "pyproject.toml"):
                continue
            addition = subprocess.run(
                ["git", "diff", "--binary", "--no-index", "--", "/dev/null", relative],
                check=False,
                capture_output=True,
                timeout=10,
            )
            if addition.returncode not in {0, 1}:
                raise RunError(f"dirty source patch could not capture: {relative}")
            patch.extend(addition.stdout)
    except (UnicodeDecodeError, OSError, subprocess.TimeoutExpired) as error:
        raise RunError("dirty source patch could not capture untracked files") from error
    return bytes(patch)


def require_execution_source(
    recorded: object,
    *,
    root: Path,
    resolver: Callable[[], dict[str, str]] = resolve_source_identity,
) -> dict[str, str]:
    """Require the controller that created a manifest before mutating its run."""

    if not validate_source_identity(recorded) or not isinstance(recorded, dict):
        raise RunError("recorded HeatStressBench source identity is unavailable")
    current = resolver()
    for field in ("version", "git_commit", "source_state"):
        if current.get(field) != recorded.get(field):
            raise RunError(f"HeatStressBench source identity differs: {field}")
    patch = recorded.get("patch")
    if recorded.get("source_state") == "dirty":
        if (
            not isinstance(patch, dict)
            or set(patch) != {"path", "sha256"}
            or patch.get("path") != "diagnostics/source.patch"
            or not isinstance(patch.get("sha256"), str)
        ):
            raise RunError("recorded HeatStressBench dirty source patch is unavailable")
        path = root / "diagnostics/source.patch"
        if not path.is_file() or sha256_file(path) != patch["sha256"]:
            raise RunError("recorded HeatStressBench dirty source patch differs")
        if current.get("source") != "git" or sha256_bytes(dirty_patch_bytes()) != patch["sha256"]:
            raise RunError("HeatStressBench dirty source patch differs")
    elif patch is not None:
        raise RunError("recorded HeatStressBench source identity differs: patch")
    return current

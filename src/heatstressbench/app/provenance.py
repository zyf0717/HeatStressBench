"""HeatStressBench application source provenance."""

from __future__ import annotations

import os
import re
import subprocess
from importlib import metadata

from heatstressbench.errors import CampaignError

GIT_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
SOURCE_STATES = {"clean", "dirty"}
SOURCES = {"environment", "git"}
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
        raise CampaignError(_UNAVAILABLE)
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
            raise CampaignError(_UNAVAILABLE)
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as error:
        raise CampaignError(_UNAVAILABLE) from error
    if status.returncode:
        raise CampaignError(_UNAVAILABLE)
    state = "dirty" if status.stdout else "clean"
    return _identity(revision.stdout.strip(), state, "git")


def validate_source_identity(value: object) -> bool:
    """Return whether a manifest value is a closed source identity."""

    return (
        isinstance(value, dict)
        and set(value) == {"git_commit", "source", "source_state", "version"}
        and isinstance(value.get("version"), str)
        and bool(value["version"])
        and isinstance(value.get("git_commit"), str)
        and GIT_COMMIT.fullmatch(value["git_commit"]) is not None
        and isinstance(value.get("source_state"), str)
        and value.get("source_state") in SOURCE_STATES
        and isinstance(value.get("source"), str)
        and value.get("source") in SOURCES
    )

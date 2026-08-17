"""Fast, read-only environment readiness checks."""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from heatstressbench import __version__
from heatstressbench.app import catalog
from heatstressbench.app.data.service import provider as data_provider
from heatstressbench.app.provenance import capture_source_identity
from heatstressbench.app.registry import manifest_provider
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.errors import HeatStressBenchError

_EXTRAS = {
    "analysis": ("numpy", "pandas", "pyarrow", "tabulate"),
    "era5": ("ecmwf.datastores", "netCDF4", "numpy", "pyarrow"),
    "parquet": ("pyarrow",),
}
_ERA5_PROVIDERS = {"era5"}
_PARQUET_PROVIDERS = {"nasa-power"}


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    status: str
    summary: str
    detail: object | None = None
    remediation: str | None = None

    def result(self) -> dict[str, object]:
        return {key: value for key, value in asdict(self).items() if value is not None}


def _runtime() -> Check:
    supported = platform.python_implementation() == "CPython" and (3, 11) <= sys.version_info < (
        3,
        15,
    )
    return Check(
        "runtime",
        "ok" if supported else "error",
        f"Python {platform.python_version()} on {platform.system()} {platform.machine()}",
        {"heatstressbench": __version__, "python_implementation": platform.python_implementation()},
        None if supported else "Install CPython 3.11 through 3.14.",
    )


def _resources() -> Check:
    warnings: list[str] = []
    try:
        catalog.index()
        for group in ("metrics", "presets", "targets"):
            for resource_id in catalog.ids(group):
                definition, _, _ = catalog.load(group, resource_id)
                if group == "presets":
                    data_provider(manifest_provider(definition))
                elif group == "targets":
                    result = check_target(resource_id)
                    warnings.extend(
                        f"{resource_id}:{item.get('code', 'unspecified')}"
                        for item in result.get("warnings", [])
                        if isinstance(item, dict)
                    )
    except (HeatStressBenchError, OSError, ValueError) as error:
        return Check(
            "resources",
            "error",
            "Packaged resources or handlers are invalid",
            str(error),
            "Reinstall HeatStressBench or repair the referenced packaged manifest.",
        )
    if warnings:
        return Check(
            "resources",
            "warning",
            "Packaged resources are usable with advisory target warnings",
            {"warnings": warnings},
        )
    return Check("resources", "ok", "Packaged resources and handlers are usable")


def _preset(reference: str | None) -> tuple[Check | None, str | None]:
    if reference is None:
        return None, None
    try:
        definition, path, _ = catalog.load("presets", reference)
        provider_id = manifest_provider(definition)
        data_provider(provider_id)
    except (HeatStressBenchError, OSError, ValueError) as error:
        return (
            Check(
                "preset",
                "error",
                f"Preset is unavailable: {reference}",
                str(error),
                "Use `hsb catalog list presets` or pass `path:<manifest.json>`.",
            ),
            None,
        )
    return (
        Check(
            "preset",
            "ok",
            f"Preset selects the {provider_id} data provider",
            {"path": str(path), "reference": reference},
        ),
        provider_id,
    )


def _work_root(work_root: Path) -> Check:
    path = work_root.expanduser().resolve()
    if path.exists() and not path.is_dir():
        return Check(
            "work-root",
            "error",
            f"Work root is not a directory: {path}",
            remediation="Choose a directory with `--work-root PATH`.",
        )
    parent = path
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        return Check(
            "work-root",
            "error",
            f"Nearest existing work-root parent is not writable: {parent}",
            remediation="Choose a writable directory with `--work-root PATH`.",
        )
    try:
        free_bytes = shutil.disk_usage(parent).free
    except OSError as error:
        return Check("work-root", "warning", "Work-root free space is unavailable", str(error))
    return Check(
        "work-root",
        "ok",
        f"Work-root parent is writable with {free_bytes} bytes free",
        {"free_bytes": free_bytes, "nearest_existing_parent": str(parent), "path": str(path)},
    )


def _source() -> Check:
    identity = capture_source_identity()
    if identity.get("source_state") != "clean":
        return Check(
            "source",
            "warning",
            "Source provenance is dirty or unavailable",
            identity,
            "Commit changes for reproducible run provenance, if needed.",
        )
    return Check("source", "ok", "Source provenance is clean", identity)


def _docker(required: bool) -> Check:
    status = "error" if required else "warning"
    remediation = "Install Docker and start a Linux container daemon."
    try:
        result = subprocess.run(
            [
                "docker",
                "version",
                "--format",
                "{{.Server.Version}} {{.Server.Os}} {{.Server.Arch}}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as error:
        return Check("docker", status, "Docker daemon is unavailable", str(error), remediation)
    fields = result.stdout.split()
    if result.returncode or len(fields) != 3:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        return Check("docker", status, "Docker daemon is unavailable", detail, remediation)
    version, operating_system, architecture = fields
    if operating_system.lower() != "linux":
        return Check(
            "docker",
            status,
            f"Docker daemon platform is unsupported: {operating_system}/{architecture}",
            {
                "architecture": architecture,
                "operating_system": operating_system,
                "version": version,
            },
            "Select a Docker daemon running Linux containers.",
        )
    return Check(
        "docker",
        "ok",
        f"Docker {version} daemon is ready on {operating_system}/{architecture}",
    )


def _missing_modules(modules: Iterable[str]) -> list[str]:
    missing = []
    for module in modules:
        try:
            available = importlib.util.find_spec(module) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            available = False
        if not available:
            missing.append(module)
    return missing


def _extras(required: str | None) -> list[Check]:
    checks = []
    for extra, modules in _EXTRAS.items():
        missing = _missing_modules(modules)
        if not missing:
            checks.append(
                Check(f"extra:{extra}", "ok", f"Optional {extra} dependencies are installed")
            )
        elif extra == required:
            checks.append(
                Check(
                    f"extra:{extra}",
                    "error",
                    f"Required {extra} dependencies are missing",
                    {"missing_modules": missing},
                    f"Run `uv sync --extra {extra}`.",
                )
            )
        else:
            checks.append(
                Check(
                    f"extra:{extra}",
                    "skipped",
                    f"Optional {extra} dependencies are not required",
                    {"missing_modules": missing},
                )
            )
    return checks


def diagnose(
    work_root: Path,
    preset: str | None = None,
    *,
    provider: str | None = None,
    require_docker: bool | None = None,
) -> dict[str, object]:
    """Return deterministic environment readiness results without changing state."""

    preset_check, provider_id = _preset(preset)
    checks = [_runtime(), _resources()]
    if preset_check is not None:
        checks.append(preset_check)
    selected_provider = provider or provider_id
    checks.extend(
        (
            _work_root(work_root),
            _source(),
            _docker(preset is not None if require_docker is None else require_docker),
        )
    )
    required_extra = (
        "era5"
        if selected_provider in _ERA5_PROVIDERS
        else "parquet"
        if selected_provider in _PARQUET_PROVIDERS
        else None
    )
    checks.extend(_extras(required_extra))
    counts = {
        status: sum(check.status == status for check in checks)
        for status in (
            "ok",
            "warning",
            "error",
            "skipped",
        )
    }
    return {
        "checks": [check.result() for check in checks],
        "context": {"preset": preset, "provider": selected_provider},
        "ready": counts["error"] == 0,
        "summary": counts,
    }

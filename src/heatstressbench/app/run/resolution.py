"""Resolve mutable run inputs into immutable datasets and target images."""

from __future__ import annotations

import re
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from itertools import count
from pathlib import Path

from heatstressbench.app.catalog import load
from heatstressbench.app.config.model import ResolvedConfig
from heatstressbench.app.data.service import BuildInputs
from heatstressbench.app.data.service import provider as data_provider
from heatstressbench.app.data.sharded import PreparedDataset, adapter_for_manifest, prepare_dataset
from heatstressbench.app.datasets.csv import build_csv_bundle
from heatstressbench.app.registry import manifest_provider
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.service import prepare as prepare_target
from heatstressbench.app.targets.versions import pypi_source_identity
from heatstressbench.errors import ExecutionError, RunError, TargetError
from heatstressbench.framework.execution import inspect_image
from heatstressbench.framework.records import canonical_json, read_object, sha256_bytes

DEFAULT_GLOBAL_ERA5_SOURCE = Path(".hsb/acquired/era5-global")
CONTENT_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class ResolvedDataset:
    prepared: PreparedDataset
    availability: str
    metadata: dict[str, object]


def default_global_era5_source(start: date, end: date) -> Path:
    return DEFAULT_GLOBAL_ERA5_SOURCE / (
        f"{start.year:04d}-{start.month:02d}_to_{end.year:04d}-{end.month:02d}"
    )


def external_dataset_source(
    root: Path,
    manifest: dict[str, object],
    explicit: Path | None,
) -> Path | None:
    reproduction = manifest.get("reproduction")
    if not isinstance(reproduction, dict) or reproduction.get("dataset") == "bundled":
        return None
    if reproduction.get("dataset") == "external-source-required":
        if explicit is None or not explicit.expanduser().resolve().is_dir():
            raise RunError("external dataset source is required; use --dataset-source PATH")
        return explicit.expanduser().resolve()
    try:
        descriptor = read_object(root / "dataset" / "manifest.json")
    except Exception as error:
        raise RunError("external dataset descriptor is unreadable") from error
    source = descriptor.get("source")
    content_id = source.get("content_id") if isinstance(source, dict) else None
    if not isinstance(content_id, str) or CONTENT_ID.fullmatch(content_id) is None:
        raise RunError("external dataset content identity differs")
    descriptor_source = descriptor.get("source")
    try:
        start = datetime.strptime(str(descriptor_source["date_from"]), "%Y-%m").date()  # type: ignore[index]
        end = datetime.strptime(str(descriptor_source["date_to"]), "%Y-%m").date()  # type: ignore[index]
    except (KeyError, TypeError, ValueError) as error:
        raise RunError("external dataset date range differs") from error
    candidate = (
        explicit.expanduser().resolve()
        if explicit is not None
        else default_global_era5_source(start, end).resolve()
    )
    if not candidate.is_dir():
        raise RunError(
            f"external dataset source is required: {content_id}; "
            f"use --dataset-source PATH or place it at {candidate}"
        )
    return candidate


def run_timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")


def reserve_output(config: ResolvedConfig) -> tuple[Path, Path]:
    config.output_root.mkdir(parents=True, exist_ok=True)
    base = f"{config.metric}-{config.purpose}-{run_timestamp()}"
    for ordinal in count():
        name = base if ordinal == 0 else f"{base}-{ordinal}"
        candidate = config.output_root / name
        reservation = config.output_root / f".{name}.reserve"
        try:
            descriptor = reservation.open("x")
        except FileExistsError:
            continue
        descriptor.close()
        if candidate.exists() or candidate.is_symlink():
            reservation.unlink()
            continue
        return candidate, reservation
    raise AssertionError("unreachable")


def existing_source_root(path: Path) -> Path:
    candidate = path if path.is_dir() else path.parent
    for root in (candidate, *candidate.parents):
        if (root / "manifest.json").is_file() or (root / "acquisition.json").is_file():
            return root.resolve()
    raise RunError(f"existing dataset path is not inside a bundle or completed acquisition: {path}")


def require_nasa_power_wind_heights(root: Path) -> None:
    """Reject obsolete POWER inputs before bundle/schema resolution obscures the remedy."""

    request_path = root / "requests.json"
    if request_path.is_file():
        try:
            record = read_object(request_path)
            parameters = record.get("parameters")
            request_items = record.get("requests")
        except Exception as error:
            raise RunError("NASA POWER request plan is unreadable") from error
        if isinstance(parameters, list) and {"WS2M", "WS10M"} <= set(parameters):
            return
        if not isinstance(request_items, list) or not request_items:
            raise RunError("NASA POWER request plan is malformed")
        try:
            start = min(str(item["start"]) for item in request_items if isinstance(item, dict))
            end = max(str(item["end"]) for item in request_items if isinstance(item, dict))
            date_from = datetime.strptime(start, "%Y%m%d").strftime("%Y-%m")
            date_to = datetime.strptime(end, "%Y%m%d").strftime("%Y-%m")
        except (KeyError, ValueError) as error:
            raise RunError("NASA POWER request dates are malformed") from error
        replacement = root.with_name(f"{root.name}-wind-heights")
        raise RunError(
            "existing NASA POWER data lacks required WS2M and WS10M wind heights; "
            "re-download without overwriting it: "
            f"hsb data acquire nasa-power {replacement} --from {date_from} --to {date_to}"
        )
    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = read_object(manifest_path)
        except Exception as error:
            raise RunError("NASA POWER manifest is unreadable") from error
        schema_id = manifest.get("schema_id")
        if schema_id == "hsb-wbgt-nasa-power-hourly-sharded-v1":
            raise RunError(
                "existing NASA POWER bundle lacks required WS2M and WS10M wind heights; "
                "re-download the source to a new path with `hsb data acquire nasa-power` "
                "and rebuild the bundle"
            )


def resolve_dataset(config: ResolvedConfig, workspace: Path) -> ResolvedDataset:
    output = workspace / "dataset"
    if config.dataset.provider == "csv":
        assert config.dataset.path is not None
        build_csv_bundle(config.dataset.path, config.dataset.mapping, output)
        return ResolvedDataset(
            prepare_dataset(output), "bundled", {"preset": None, "provider": "csv"}
        )
    preset_id = config.dataset.preset or "generator-n"
    definition, preset_path, preset_digest = load("presets", preset_id)
    provider_id = manifest_provider(definition)
    implementation = data_provider(provider_id)
    source = None
    source_metadata: dict[str, object] = {}
    if config.dataset.path is not None:
        existing = existing_source_root(config.dataset.path)
        if provider_id == "nasa-power":
            require_nasa_power_wind_heights(existing)
        manifest_path = existing / "manifest.json"
        adapter = adapter_for_manifest(manifest_path) if manifest_path.is_file() else None
        expected_schema = definition.get("schema")
        manifest = read_object(manifest_path) if adapter is not None else {}
        actual_schema = manifest.get("schema_id")
        if actual_schema is None:
            schema = manifest.get("schema")
            actual_schema = schema.get("id") if isinstance(schema, dict) else schema
        if adapter is not None and actual_schema == expected_schema:
            external_source = None
            content_id = None
            if actual_schema == "hsb-wbgt-era5-global-hourly-monthly-v2":
                descriptor_source = manifest.get("source")
                content_id = (
                    descriptor_source.get("content_id")
                    if isinstance(descriptor_source, dict)
                    else None
                )
                if not isinstance(content_id, str):
                    raise RunError("external dataset content identity differs")
                descriptor_source = manifest.get("source")
                try:
                    source_start = datetime.strptime(
                        str(descriptor_source["date_from"]),
                        "%Y-%m",  # type: ignore[index]
                    ).date()
                    source_end = datetime.strptime(
                        str(descriptor_source["date_to"]),
                        "%Y-%m",  # type: ignore[index]
                    ).date()
                except (KeyError, TypeError, ValueError) as error:
                    raise RunError("external dataset date range differs") from error
                external_source = default_global_era5_source(source_start, source_end).resolve()
                if not external_source.is_dir():
                    raise RunError(
                        f"external dataset source is required: {content_id}; "
                        f"place it at {external_source} or select the acquisition path"
                    )
            return ResolvedDataset(
                prepare_dataset(
                    existing,
                    start=(
                        config.dataset.date_from if provider_id in {"era5", "nasa-power"} else None
                    ),
                    end=(config.dataset.date_to if provider_id in {"era5", "nasa-power"} else None),
                    external_source=external_source,
                ),
                "external-content-addressed" if external_source is not None else "bundled",
                {
                    "input_source": {
                        "kind": "bundle",
                        **({"content_id": content_id} if isinstance(content_id, str) else {}),
                    },
                    "preset": preset_id,
                    "preset_sha256": preset_digest,
                    "provider": provider_id,
                },
            )
        source = existing
        source_metadata = {"input_source": {"kind": "acquisition"}}
    elif implementation.acquire is not None:
        assert config.dataset.date_from is not None and config.dataset.date_to is not None
        source = (
            default_global_era5_source(config.dataset.date_from, config.dataset.date_to).resolve()
            if provider_id == "era5" and preset_id == "era5-global"
            else workspace / "acquisition"
        )
        provider_label = {"era5": "ERA5", "nasa-power": "NASA POWER"}.get(provider_id, provider_id)
        print(
            f"Starting or resuming {provider_label} remote acquisition "
            f"({config.dataset.date_from} through {config.dataset.date_to})...\n"
            f"Acquisition path: {source}",
            file=sys.stderr,
            flush=True,
        )
        implementation.acquire(
            preset_path, source, config.dataset.date_from, config.dataset.date_to
        )
    inputs = BuildInputs(preset_path, source=source)
    prepare = getattr(implementation, "prepare", None)
    verified = (
        prepare(output, inputs, config.dataset.date_from, config.dataset.date_to)
        if prepare is not None
        else None
    )
    if prepare is None:
        implementation.build(output, inputs)
    acquisition = getattr(verified, "acquisition", None)
    content_id = getattr(acquisition, "content_id", None)
    if isinstance(content_id, str):
        source_metadata["input_source"] = {
            "content_id": content_id,
            "kind": "acquisition",
        }
    return ResolvedDataset(
        prepare_dataset(
            output,
            start=(config.dataset.date_from if provider_id in {"era5", "nasa-power"} else None),
            end=config.dataset.date_to if provider_id in {"era5", "nasa-power"} else None,
            verified=verified,
        ),
        (
            "bundled"
            if provider_id != "era5" or preset_id != "era5-global"
            else "external-content-addressed"
        ),
        {
            **source_metadata,
            "preset": preset_id,
            "preset_sha256": preset_digest,
            "provider": provider_id,
        },
    )


def target_source(target: str, version: str, workspace: Path) -> Path | None:
    checked = check_target(target, version)
    recipe = checked["recipe"]
    assert isinstance(recipe, dict)
    acquisition = recipe.get("acquisition")
    revision = recipe.get("revision")
    if not isinstance(acquisition, dict) or acquisition.get("mode") not in {
        "git-fetch-exact-commit-verify-single-blob",
        "git-exact-commit",
        "r-github-exact-commit",
    }:
        return None
    if not isinstance(revision, dict):
        raise TargetError(f"target source identity is incomplete: {target}")
    url = acquisition.get("url")
    commit = revision.get("commit")
    if not isinstance(url, str) or not isinstance(commit, str):
        raise TargetError(f"target source identity is incomplete: {target}")
    source = workspace / f"source-{target}"
    source.mkdir()
    commands = (
        ["git", "-C", str(source), "init", "--quiet"],
        # Preserve pinned source hashes across host Git line-ending defaults.
        ["git", "-C", str(source), "config", "--local", "core.autocrlf", "false"],
        ["git", "-C", str(source), "config", "--local", "core.eol", "lf"],
        ["git", "-C", str(source), "fetch", "--quiet", "--depth=1", url, commit],
        ["git", "-C", str(source), "checkout", "--quiet", "--detach", commit],
    )
    try:
        for command in commands:
            result = subprocess.run(command, check=False, capture_output=True, text=True)
            if result.returncode:
                raise TargetError(
                    f"target source acquisition failed: {target}: "
                    f"{result.stderr.strip() or result.stdout.strip()}"
                )
    except OSError as error:
        raise TargetError(f"target source acquisition failed: {target}") from error
    return source


def resolve_images(config: ResolvedConfig, workspace: Path) -> dict[str, dict[str, object]]:
    images = {}
    targets = config.enabled_targets
    total = len(targets)
    for ordinal, target in enumerate(targets, start=1):
        checked = check_target(target.id, target.requested_version)
        recipe = checked["recipe"]
        assert isinstance(recipe, dict)
        acquisition = recipe.get("acquisition")
        artifact: dict[str, str] | None = None
        if isinstance(acquisition, dict) and isinstance(acquisition.get("source_sha256"), str):
            artifact = {"sha256": str(acquisition["source_sha256"])}
            if isinstance(acquisition.get("source_url"), str):
                artifact["url"] = str(acquisition["source_url"])
        elif (
            target.version_support == "untested-version"
            and isinstance(acquisition, dict)
            and acquisition.get("mode") == "r-cran-exact-version-verify-source"
        ):
            artifact = r_source_identity(
                str(acquisition.get("package")),
                target.requested_version,
                acquisition.get("repositories"),
            )
        elif (
            target.version_support == "untested-version"
            and isinstance(acquisition, dict)
            and acquisition.get("mode") == "pypi-exact-version"
        ):
            artifact = pypi_source_identity(
                str(acquisition.get("package")), target.requested_version
            )
        adapter_build_sha256 = sha256_bytes(canonical_json(checked["files"]))
        identity = sha256_bytes(
            canonical_json(
                {
                    "adapter_build_sha256": adapter_build_sha256,
                    "recipe": recipe,
                    "source_artifact": artifact,
                }
            )
        )
        reference = f"heatstressbench/{target.id}:{identity[:12]}"
        try:
            image = inspect_image(reference)
        except ExecutionError:
            print(
                f"[images {ordinal}/{total}] {target.id} {target.requested_version}: building...",
                file=sys.stderr,
                flush=True,
            )
            prepare_target(
                target.id,
                version=target.requested_version,
                source=target_source(target.id, target.requested_version, workspace),
                image=reference,
                build_args=[],
                source_artifact=(
                    artifact
                    if artifact is not None
                    and isinstance(acquisition, dict)
                    and "source_sha256" not in acquisition
                    else None
                ),
            )
            image = inspect_image(reference)
            status = "ready"
        else:
            status = "cached"
        print(
            f"[images {ordinal}/{total}] {target.id} {target.requested_version}: {status}",
            file=sys.stderr,
            flush=True,
        )
        version_resolution = dict(checked["version"])
        version_resolution["support"] = target.version_support
        if artifact is not None:
            version_resolution["source_artifact"] = artifact
        image["target_version"] = target.requested_version
        image["version_resolution"] = version_resolution
        images[target.id] = image
    print(f"Images ready: {total}/{total}", file=sys.stderr, flush=True)
    return images


def r_source_identity(package: str, version: str, repositories: object) -> dict[str, str]:
    if not package or not version:
        raise TargetError("R target package identity is incomplete")
    if (
        not isinstance(repositories, list)
        or not repositories
        or not all(isinstance(repository, str) and repository for repository in repositories)
    ):
        raise TargetError("R target repositories are incomplete")
    filename = f"{package}_{version}.tar.gz"
    primary, *fallbacks = (repository.rstrip("/") for repository in repositories)
    urls = (
        f"{primary}/src/contrib/{filename}",
        f"{primary}/src/contrib/Archive/{package}/{filename}",
        *(f"{repository}/src/contrib/{filename}" for repository in fallbacks),
    )
    for url in urls:
        digest = sha256()
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                while chunk := response.read(1024 * 1024):
                    digest.update(chunk)
        except (OSError, urllib.error.URLError):
            continue
        return {"filename": filename, "sha256": digest.hexdigest(), "url": url}
    raise TargetError(
        f"target version is unavailable from configured R repositories: {package} {version}"
    )

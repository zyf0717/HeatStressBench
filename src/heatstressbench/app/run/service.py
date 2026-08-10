"""Single application service for the resolved run engine."""

from __future__ import annotations

import re
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from hashlib import sha256
from itertools import count
from pathlib import Path

from heatstressbench.app.analysis.pairwise import (
    analyze_run,
    default_analysis_output,
    write_pairwise_analysis,
)
from heatstressbench.app.catalog import load
from heatstressbench.app.config import load_yaml, resolve_config
from heatstressbench.app.config.model import ResolvedConfig
from heatstressbench.app.data.service import BuildInputs
from heatstressbench.app.data.service import provider as data_provider
from heatstressbench.app.data.sharded import PreparedDataset, adapter_for_manifest, prepare_dataset
from heatstressbench.app.datasets.csv import build_csv_bundle
from heatstressbench.app.provenance import require_execution_source
from heatstressbench.app.registry import manifest_provider
from heatstressbench.app.run import engine
from heatstressbench.app.run import performance as performance_run
from heatstressbench.app.run.common import valid_image
from heatstressbench.app.run.manifests import (
    load_bundle_manifest,
    load_run_manifest,
    write_bundle_manifest,
)
from heatstressbench.app.run.state import read as read_state
from heatstressbench.app.run.state import set_phase
from heatstressbench.app.targets.contribution import write_candidates
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.service import prepare as prepare_target
from heatstressbench.errors import ExecutionError, RunError, TargetError
from heatstressbench.framework.execution import inspect_image, remove_tree
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    sha256_bytes,
    sha256_file,
)

DEFAULT_GLOBAL_ERA5_SOURCE = Path(".hsb/acquired/era5-global-2025")
CONTENT_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _external_dataset_source(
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
    candidate = (
        explicit.expanduser().resolve()
        if explicit is not None
        else DEFAULT_GLOBAL_ERA5_SOURCE.resolve()
    )
    if not candidate.is_dir():
        raise RunError(
            f"external dataset source is required: {content_id}; "
            f"use --dataset-source PATH or place it at {candidate}"
        )
    return candidate


def _run_timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")


def _new_run_output(config: ResolvedConfig) -> tuple[Path, Path]:
    config.output_root.mkdir(parents=True, exist_ok=True)
    base = f"{config.metric}-{config.mode}-{_run_timestamp()}"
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


def _existing_source_root(path: Path) -> Path:
    candidate = path if path.is_dir() else path.parent
    for root in (candidate, *candidate.parents):
        if (root / "manifest.json").is_file() or (root / "acquisition.json").is_file():
            return root.resolve()
    raise RunError(f"existing dataset path is not inside a bundle or completed acquisition: {path}")


def _dataset(
    config: ResolvedConfig, workspace: Path
) -> tuple[PreparedDataset, str, dict[str, object]]:
    output = workspace / "dataset"
    if config.dataset.provider == "csv":
        assert config.dataset.path is not None
        build_csv_bundle(config.dataset.path, config.dataset.mapping, output)
        return prepare_dataset(output), "bundled", {"preset": None, "provider": "csv"}
    preset_id = config.dataset.preset or "generator-n"
    definition, preset_path, preset_digest = load("presets", preset_id)
    provider_id = manifest_provider(definition)
    implementation = data_provider(provider_id)
    source = None
    source_metadata: dict[str, object] = {}
    if config.dataset.path is not None:
        existing = _existing_source_root(config.dataset.path)
        manifest_path = existing / "manifest.json"
        adapter = adapter_for_manifest(manifest_path) if manifest_path.is_file() else None
        expected_schema = definition.get("schema")
        if provider_id == "era5" and expected_schema is None:
            from heatstressbench.app.data.era5 import SCHEMA_ID as expected_schema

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
                external_source = DEFAULT_GLOBAL_ERA5_SOURCE.resolve()
                if not external_source.is_dir():
                    raise RunError(
                        f"external dataset source is required: {content_id}; "
                        f"place it at {external_source} or select the acquisition path"
                    )
            return (
                prepare_dataset(
                    existing,
                    start=config.dataset.date_from,
                    end=config.dataset.date_to,
                    external_source=external_source,
                ),
                ("external-content-addressed" if external_source is not None else "bundled"),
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
        source = (
            DEFAULT_GLOBAL_ERA5_SOURCE.resolve()
            if provider_id == "era5" and preset_id == "era5-global-2025"
            else workspace / "acquisition"
        )
        implementation.acquire(preset_path, source)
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
    return (
        prepare_dataset(
            output,
            start=config.dataset.date_from,
            end=config.dataset.date_to,
            verified=verified,
        ),
        "bundled"
        if provider_id != "era5" or preset_id != "era5-global-2025"
        else "external-content-addressed",
        {
            **source_metadata,
            "preset": preset_id,
            "preset_sha256": preset_digest,
            "provider": provider_id,
        },
    )


def _target_source(target: str, version: str, workspace: Path) -> Path | None:
    checked = check_target(target, version)
    recipe = checked["recipe"]
    assert isinstance(recipe, dict)
    acquisition = recipe.get("acquisition")
    revision = recipe.get("revision")
    if (
        not isinstance(acquisition, dict)
        or acquisition.get("mode") != "git-fetch-exact-commit-verify-single-blob"
    ):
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
        ["git", "-C", str(source), "fetch", "--quiet", "--depth=1", url, commit],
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


def _images(config: ResolvedConfig, workspace: Path) -> dict[str, dict[str, object]]:
    images = {}
    for target in config.enabled_targets:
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
            artifact = _r_source_identity(
                str(acquisition.get("package")),
                target.requested_version,
                acquisition.get("repositories"),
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
            prepare_target(
                target.id,
                version=target.requested_version,
                source=_target_source(target.id, target.requested_version, workspace),
                image=reference,
                build_args=(
                    [
                        f"TARGET_SOURCE_SHA256={artifact['sha256']}",
                        *(
                            [f"TARGET_SOURCE_URL={artifact['url']}"]
                            if isinstance(artifact.get("url"), str)
                            else []
                        ),
                    ]
                    if artifact is not None
                    and isinstance(acquisition, dict)
                    and "source_sha256" not in acquisition
                    else []
                ),
            )
            image = inspect_image(reference)
        version_resolution = dict(checked["version"])
        version_resolution["support"] = target.version_support
        if artifact is not None:
            version_resolution["source_artifact"] = artifact
        image["target_version"] = target.requested_version
        image["version_resolution"] = version_resolution
        images[target.id] = image
    return images


def _r_source_identity(package: str, version: str, repositories: object) -> dict[str, str]:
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


def _finish(root: Path, *, pairwise: bool) -> dict[str, object]:
    manifest = load_run_manifest(root)
    require_execution_source(
        manifest.get("heatstressbench"), root=root, resolver=engine.resolve_source_identity
    )
    if pairwise:
        set_phase(root, "analyzing", section="analysis", status="running")
        try:
            output = default_analysis_output(root)
            write_pairwise_analysis(analyze_run(root), output, overwrite=output.exists())
        except Exception as error:
            set_phase(
                root,
                "failed",
                section="analysis",
                status="failed",
                failure=str(error),
                terminal=True,
            )
            write_bundle_manifest(root, verification="succeeded")
            raise
        set_phase(root, "analyzing", section="analysis", status="succeeded")
    else:
        set_phase(root, "analyzing", section="analysis", status="skipped")
    contributions = write_candidates(root)
    bundle = write_bundle_manifest(root, verification="succeeded")
    state = set_phase(root, "succeeded", terminal=True)
    return {
        "bundle": bundle,
        "contributions": contributions,
        "manifest": load_run_manifest(root),
        "run": str(root.resolve()),
        "state": state,
    }


def _failure_bundle(root: Path) -> None:
    if not (root / "run-manifest.json").is_file() or (root / "bundle-manifest.json").exists():
        return
    state = read_state(root)
    verification = state.get("verification")
    status = verification.get("status") if isinstance(verification, dict) else "pending"
    write_bundle_manifest(root, verification=str(status))


def _archive_failure_bundle(root: Path) -> None:
    source = root / "bundle-manifest.json"
    if not source.is_file():
        return
    try:
        if read_object(source).get("verification") == "succeeded":
            return
    except Exception:
        pass
    diagnostics = root / "diagnostics"
    diagnostics.mkdir(exist_ok=True)
    ordinal = 1
    while (destination := diagnostics / f"failed-bundle-{ordinal:03d}.json").exists():
        ordinal += 1
    source.rename(destination)


def _archive_recovery_state(root: Path) -> None:
    source = root / "state.json"
    diagnostics = root / "diagnostics"
    diagnostics.mkdir(exist_ok=True)
    ordinal = 1
    while (destination := diagnostics / f"recovery-state-{ordinal:03d}.json").exists():
        ordinal += 1
    atomic_write(destination, source.read_bytes())
    destination.chmod(0o444)


def execute_config(path: Path) -> dict[str, object]:
    """Validate user YAML, resolve all mutable inputs, and execute one run."""

    loaded = load_yaml(path)
    config = resolve_config(loaded)
    output, reservation = _new_run_output(config)
    workspace: Path | None = None
    try:
        workspace = Path(tempfile.mkdtemp(prefix="hsb-run-", dir=config.output_root))
        dataset, dataset_availability, dataset_metadata = _dataset(config, workspace)
        images = _images(config, workspace)
        target_order = tuple(target.id for target in config.enabled_targets)
        try:
            if config.mode == "performance":
                performance = config.performance
                if performance is None:
                    raise RunError("performance configuration is unavailable")
                manifest = performance_run.prepare(
                    dataset,
                    output,
                    images,
                    target_order=target_order,
                    rounds=performance.rounds,
                    warmup_rounds=performance.warmup_rounds,
                    cycles=performance.cycles,
                    cpu=performance.cpu,
                    timeout=config.timeout,
                    maximum_rows_per_shard=engine.DEFAULT_MAXIMUM_ROWS_PER_SHARD,
                    input_bytes=loaded.raw,
                    dataset_availability=dataset_availability,
                    dataset_metadata=dataset_metadata,
                    maximum_workers=config.scheduler.workers,
                    maximum_materializers=config.scheduler.materializers,
                    verification_workers=config.scheduler.verification_workers,
                )
                performance_run.execute(output, manifest, dataset)
            else:
                engine.start(
                    dataset,
                    output,
                    images,
                    cycles=config.cycles,
                    timeout=config.timeout,
                    maximum_workers=config.scheduler.workers,
                    maximum_materializers=config.scheduler.materializers,
                    verification_workers=config.scheduler.verification_workers,
                    target_order=target_order,
                    input_bytes=loaded.raw,
                    pairwise=config.pairwise,
                    dataset_availability=dataset_availability,
                    dataset_metadata=dataset_metadata,
                )
        except Exception:
            _failure_bundle(output)
            raise
        return _finish(output, pairwise=config.pairwise)
    finally:
        if workspace is not None:
            remove_tree(workspace)
        reservation.unlink(missing_ok=True)


def execute_manifest(
    path: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    """Execute an exact rerun from immutable resolved identities."""

    path = path.expanduser().resolve()
    source_root = path.parent
    manifest = load_run_manifest(source_root)
    require_execution_source(
        manifest.get("heatstressbench"), root=source_root, resolver=engine.resolve_source_identity
    )
    execution = manifest.get("execution")
    scheduler = manifest.get("scheduler")
    targets = manifest.get("targets")
    dataset_record = manifest.get("dataset")
    reproduction = manifest.get("reproduction")
    analysis = manifest.get("analysis")
    if not all(
        isinstance(value, dict)
        for value in (dataset_record, execution, scheduler, targets, reproduction)
    ):
        raise RunError("resolved rerun manifest is incomplete")
    assert (
        isinstance(dataset_record, dict)
        and isinstance(execution, dict)
        and isinstance(scheduler, dict)
        and isinstance(targets, dict)
    )
    target_order = execution.get("target_order")
    if not isinstance(target_order, list) or not all(
        isinstance(item, str) for item in target_order
    ):
        raise RunError("resolved rerun target order differs")
    images = {}
    for target in target_order:
        record = targets.get(target)
        image = record.get("image") if isinstance(record, dict) else None
        if not isinstance(image, dict) or not valid_image(image):
            raise RunError(f"resolved rerun image identity differs: {target}")
        images[target] = image
    input_path = source_root / "input.yaml"
    input_bytes = input_path.read_bytes() if input_path.is_file() else None
    input_record = manifest.get("input")
    if isinstance(input_record, dict) and (
        input_bytes is None or sha256_file(input_path) != input_record.get("sha256")
    ):
        raise RunError("resolved rerun input YAML identity differs")
    output = source_root.with_name(f"{source_root.name}-rerun-{uuid.uuid4().hex[:8]}")
    pairwise = isinstance(analysis, dict) and analysis.get("pairwise") is True
    external_source = _external_dataset_source(source_root, manifest, dataset_source)
    prepared_dataset = engine._restore_dataset(source_root, manifest, None, external_source)
    if manifest.get("mode") == "performance":
        performance = execution.get("performance")
        workloads = execution.get("workloads")
        if not isinstance(performance, dict) or not isinstance(workloads, dict):
            raise RunError("resolved performance rerun manifest is incomplete")
        policy = performance.get("timeout_policy")
        timeout = (
            int(policy["seconds"])
            if isinstance(policy, dict) and policy.get("kind") == "explicit"
            else None
        )
        rerun_manifest = performance_run.prepare(
            prepared_dataset,
            output,
            images,
            target_order=tuple(target_order),
            rounds=int(performance["rounds"]),
            warmup_rounds=int(performance["warmup_rounds"]),
            cycles=int(execution["cycles"]),
            cpu=performance.get("cpu") if isinstance(performance.get("cpu"), int) else None,
            timeout=timeout,
            maximum_rows_per_shard=engine.DEFAULT_MAXIMUM_ROWS_PER_SHARD,
            input_bytes=input_bytes,
            dataset_availability=str(reproduction["dataset"]),
            expected_targets=targets,
            expected_workloads=workloads,
            dataset_metadata={
                key: dataset_record.get(key)
                for key in ("preset", "preset_sha256", "provider")
                if key in dataset_record
            },
            maximum_workers=int(scheduler.get("maximum_workers", 1)),
            maximum_materializers=int(scheduler.get("maximum_materializers", 1)),
            verification_workers=int(scheduler.get("verification_workers", 1)),
        )
        performance_run.execute(output, rerun_manifest, prepared_dataset)
        return _finish(output, pairwise=False)
    engine.start(
        prepared_dataset,
        output,
        images,
        cycles=int(execution["cycles"]),
        timeout=int(execution["timeout_seconds"]),
        maximum_rows_per_shard=int(execution["maximum_rows_per_shard"]),
        maximum_workers=int(scheduler["maximum_workers"]),
        maximum_materializers=int(scheduler["maximum_materializers"]),
        verification_workers=int(scheduler.get("verification_workers", 1)),
        target_order=tuple(target_order),
        input_bytes=input_bytes,
        pairwise=pairwise,
        dataset_availability=str(reproduction["dataset"]),
        expected_targets=targets,
        dataset_metadata={
            key: dataset_record.get(key)
            for key in ("preset", "preset_sha256", "provider")
            if key in dataset_record
        },
    )
    return _finish(output, pairwise=pairwise)


def execute(
    path: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    if path.name == "run-manifest.json":
        return execute_manifest(path, dataset_source=dataset_source)
    if dataset_source is not None:
        raise RunError("--dataset-source is supported only for manifest reruns")
    return execute_config(path)


def resume_run(
    root: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    manifest = load_run_manifest(root)
    existing_state = read_state(root)
    if (root / "bundle-manifest.json").exists() and existing_state.get("phase") == "succeeded":
        return {
            "already_completed": True,
            "bundle": load_bundle_manifest(root),
            "contributions": [],
            "manifest": manifest,
            "run": str(root.resolve()),
            "state": existing_state,
        }
    require_execution_source(
        manifest.get("heatstressbench"),
        root=root.resolve(),
        resolver=engine.resolve_source_identity,
    )
    _archive_failure_bundle(root)
    _archive_recovery_state(root)
    external_source = _external_dataset_source(root.resolve(), manifest, dataset_source)
    try:
        if manifest.get("mode") == "performance":
            performance_run.execute(
                root,
                manifest,
                engine._restore_dataset(root, manifest, None, external_source),
            )
        else:
            scheduler = manifest.get("scheduler")
            if not isinstance(scheduler, dict):
                raise RunError("run scheduler definition differs")
            engine.resume(
                root,
                external_source=external_source,
                verification_workers=int(scheduler.get("verification_workers", 1)),
            )
    except Exception:
        _failure_bundle(root)
        raise
    analysis = manifest.get("analysis")
    pairwise = isinstance(analysis, dict) and analysis.get("pairwise") is True
    return {**_finish(root, pairwise=pairwise), "already_completed": False}


def status(root: Path) -> dict[str, object]:
    manifest = load_run_manifest(root)
    state = read_state(root)
    units = state["units"]
    assert isinstance(units, dict)
    counts = {
        status_id: sum(
            isinstance(unit, dict) and unit.get("status") == status_id for unit in units.values()
        )
        for status_id in ("failed", "running", "succeeded")
    }
    contribution_root = root / "contribution" / "targets"
    contributions = (
        [str(path.resolve()) for path in sorted(contribution_root.iterdir()) if path.is_dir()]
        if contribution_root.is_dir()
        else []
    )
    return {
        "analysis": state["analysis"],
        "contributions": contributions,
        "execution": state["execution"],
        "manifest": str(root.resolve() / "run-manifest.json"),
        "phase": state["phase"],
        "reproduction": manifest["reproduction"],
        "run": str(root.resolve()),
        "units": counts,
        "verification": state["verification"],
    }


def verify_run(
    root: Path,
    *,
    dataset_source: Path | None = None,
) -> dict[str, object]:
    """Force complete result verification and persist evidence when source-pinned."""

    root = root.expanduser().resolve()
    manifest = load_run_manifest(root)
    scheduler = manifest.get("scheduler")
    if not isinstance(scheduler, dict):
        raise RunError("run scheduler definition differs")
    try:
        require_execution_source(
            manifest.get("heatstressbench"), root=root, resolver=engine.resolve_source_identity
        )
    except RunError:
        persist = False
    else:
        persist = True
    external_source = _external_dataset_source(root, manifest, dataset_source)
    result = engine.verify(
        root,
        external_source=external_source,
        verification_workers=int(scheduler.get("verification_workers", 1)),
        persist=persist,
    )
    return {
        "manifest": result,
        "persisted": persist,
        "run": str(root),
        "status": result.get("status"),
    }


def analyze(root: Path, *, overwrite: bool = False) -> dict[str, object]:
    """Add or retry pairwise analysis without executing targets."""

    root = root.expanduser().resolve()
    manifest = load_run_manifest(root)
    require_execution_source(
        manifest.get("heatstressbench"), root=root, resolver=engine.resolve_source_identity
    )
    if manifest.get("mode") != "comparison":
        raise RunError("pairwise analysis requires a comparison run")
    state = read_state(root)
    verification = state.get("verification")
    if not isinstance(verification, dict) or verification.get("status") != "succeeded":
        raise RunError("pairwise analysis requires successfully verified results")
    destination = default_analysis_output(root)
    extension_path = root / "analysis" / "manifest.json"
    if extension_path.exists() and not overwrite:
        raise RunError(f"analysis manifest already exists: {extension_path}")
    set_phase(root, "analyzing", section="analysis", status="running")
    try:
        result = write_pairwise_analysis(analyze_run(root), destination, overwrite=overwrite)
        artifacts = [
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
            for path in sorted(destination.rglob("*"))
            if path.is_file() and not path.is_symlink()
        ]
        extension = {
            "artifacts": artifacts,
            "created_at_utc": engine._now(),
            "format_version": 1,
            "manifest_type": "run-analysis",
            "root_bundle_sha256": (
                sha256_file(root / "bundle-manifest.json")
                if (root / "bundle-manifest.json").is_file()
                else None
            ),
            "run_manifest_sha256": sha256_file(root / "run-manifest.json"),
        }
        if extension_path.exists():
            extension_path.chmod(0o644)
        atomic_write(extension_path, canonical_json(extension))
        extension_path.chmod(0o444)
    except Exception as error:
        set_phase(
            root, "failed", section="analysis", status="failed", failure=str(error), terminal=True
        )
        raise
    set_phase(root, "succeeded", section="analysis", status="succeeded", terminal=True)
    return {"analysis": result, "manifest": str(extension_path), "run": str(root)}

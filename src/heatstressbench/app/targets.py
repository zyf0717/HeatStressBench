"""Packaged target recipe checks and directly runnable Docker preparation."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

from heatstressbench.app.catalog import load
from heatstressbench.errors import TargetError
from heatstressbench.framework.records import (
    file_inventory,
    read_object,
    safe_relative,
)

GIT_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
UPSTREAM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?\Z")
TARGET_LABEL = "org.heatstressbench.target"
VARIANT_LABEL = "org.heatstressbench.variant"
DERIVED_BASE_VARIANTS = {"nasa-power": "generated", "era5": "nasa-power"}


def validate_upstream_identity(value: object) -> bool:
    """Return whether a value is one closed normalized upstream identity."""

    if not isinstance(value, dict) or set(value) not in (
        {"kind", "value"},
        {"kind", "name", "value"},
    ):
        return False
    kind = value.get("kind")
    identity = value.get("value")
    name = value.get("name")
    return (
        kind in {"package-version", "git-commit", "source-file-sha256"}
        and isinstance(identity, str)
        and bool(identity)
        and not identity.isspace()
        and (kind != "git-commit" or GIT_COMMIT.fullmatch(identity) is not None)
        and (kind != "source-file-sha256" or SHA256.fullmatch(identity) is not None)
        and (
            "name" not in value
            or (isinstance(name, str) and UPSTREAM_NAME.fullmatch(name) is not None)
        )
    )


def upstream_identity(recipe: dict[str, object]) -> dict[str, str]:
    """Normalize the recipe's authoritative upstream implementation identity."""

    revision = recipe.get("revision")
    acquisition = recipe.get("acquisition")
    if not isinstance(revision, dict) or not isinstance(acquisition, dict):
        raise TargetError("target has no upstream implementation identity")
    mode = acquisition.get("mode")
    if mode == "git-fetch-exact-commit-verify-single-blob":
        kind, field, pattern = "source-file-sha256", "file_sha256", SHA256
        name = None
    elif isinstance(mode, str) and "exact-version" in mode:
        kind, field, pattern = "package-version", "version", None
        name = acquisition.get("package")
    elif isinstance(mode, str) and "exact-commit" in mode:
        kind, field, pattern = "git-commit", "commit", GIT_COMMIT
        name = acquisition.get("repository")
    else:
        supported = [field for field in ("version", "commit", "file_sha256") if field in revision]
        if len(supported) != 1:
            raise TargetError("target has ambiguous upstream implementation identity")
        field = supported[0]
        kind, pattern = {
            "version": ("package-version", None),
            "commit": ("git-commit", GIT_COMMIT),
            "file_sha256": ("source-file-sha256", SHA256),
        }[field]
        name = acquisition.get("package") if field == "version" else acquisition.get("repository")
    value = revision.get(field)
    if (
        not isinstance(value, str)
        or not value
        or (pattern is not None and pattern.fullmatch(value) is None)
    ):
        raise TargetError("target has malformed upstream implementation identity")
    result = {"kind": kind, "value": value}
    if isinstance(name, str) and UPSTREAM_NAME.fullmatch(name) is not None:
        result["name"] = name
    if not validate_upstream_identity(result):
        raise TargetError("target has malformed upstream implementation identity")
    return result


def check(target_id: str) -> dict[str, object]:
    recipe, path, digest = load("targets", target_id)
    root = path.parent
    runtime_path = root / "environment" / "runtime.json"
    required = [root / "adapters", root / "environment"]
    if not all(item.exists() for item in required):
        raise TargetError(f"target resources are incomplete: {target_id}")
    warnings: list[dict[str, str]] = []
    if not (root / "capabilities.json").is_file():
        warnings.append({"code": "capabilities-missing", "severity": "warning"})
    revision = recipe.get("revision")
    acquisition = recipe.get("acquisition")
    if not isinstance(revision, dict) or not isinstance(acquisition, dict):
        raise TargetError(f"target identity is incomplete: {target_id}")
    immutable = any(
        isinstance(revision.get(name), str) and revision[name]
        for name in ("commit", "file_sha256", "version")
    )
    if not immutable or not isinstance(acquisition.get("url"), str):
        raise TargetError(f"target upstream identity is not immutable: {target_id}")
    if acquisition.get("mode") == "r-cran-exact-version-verify-source":
        source_sha256 = acquisition.get("source_sha256")
        if not isinstance(source_sha256, str) or SHA256.fullmatch(source_sha256) is None:
            raise TargetError(f"target source digest is invalid: {target_id}")
    if runtime_path.is_file():
        runtime = read_object(runtime_path)
        if runtime.get("informational") is not True or not isinstance(runtime.get("tested"), dict):
            warnings.append({"code": "runtime-documentation-invalid", "severity": "warning"})
    else:
        warnings.append({"code": "runtime-documentation-missing", "severity": "warning"})
    recipe_id = recipe.get("id")
    if not isinstance(recipe_id, str) or not recipe_id:
        raise TargetError(f"target recipe ID is invalid: {target_id}")
    return {
        "exploratory": True,
        "files": file_inventory(root),
        "recipe": recipe,
        "recipe_sha256": digest,
        "target": recipe_id,
        "upstream": upstream_identity(recipe),
        "warnings": warnings,
    }


def _verify_source(recipe: dict[str, object], source: Path | None) -> tuple[str, bytes] | None:
    revision = recipe["revision"]
    assert isinstance(revision, dict)
    mode = recipe["acquisition"]["mode"]  # type: ignore[index]
    if mode.startswith("pypi-"):
        if source is not None:
            raise TargetError("package target preparation does not accept a source tree")
        return None
    if source is None or not source.is_dir():
        raise TargetError("target preparation requires --source for this recipe")
    if mode == "git-fetch-exact-commit-verify-single-blob":
        relative = revision.get("path")
        commit = revision.get("commit")
        expected_blob = revision.get("git_blob")
        expected_sha256 = revision.get("file_sha256")
        if not all(isinstance(value, str) for value in (relative, commit, expected_blob)):
            raise TargetError("target source identity is incomplete")
        assert isinstance(relative, str)
        assert isinstance(commit, str)
        assert isinstance(expected_blob, str)
        safe_relative(relative)
        try:
            resolved = subprocess.run(
                ["git", "-C", str(source), "rev-parse", f"{commit}:{relative}"],
                check=False,
                capture_output=True,
                text=True,
            )
            extracted = subprocess.run(
                ["git", "-C", str(source), "cat-file", "blob", expected_blob],
                check=False,
                capture_output=True,
            )
        except FileNotFoundError as error:
            raise TargetError("Git is unavailable") from error
        if resolved.returncode or resolved.stdout.strip() != expected_blob:
            raise TargetError("target source Git blob differs")
        if extracted.returncode or sha256(extracted.stdout).hexdigest() != expected_sha256:
            raise TargetError("target source file digest differs")
        return Path(relative).name, extracted.stdout
    result = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or result.stdout.strip() != revision.get("commit"):
        raise TargetError("target source commit differs")
    return None


def _implementation_identity(recipe: dict[str, object]) -> tuple[str, str]:
    revision = recipe["revision"]
    assert isinstance(revision, dict)
    if set(revision) == {"version"}:
        label = "org.opencontainers.image.version"
        value = revision.get("version")
    else:
        label = "org.opencontainers.image.revision"
        value = revision.get("commit") or revision.get("file_sha256")
    if not isinstance(value, str) or not value:
        raise TargetError("target has no upstream implementation identity")
    return label, value


def _verify_base_image(
    image: str,
    label: str,
    expected_identity: str,
    *,
    expected_target: str,
    expected_variant: str,
) -> list[dict[str, object]]:
    try:
        inspected = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                image,
                "--format",
                (
                    f'{{{{.Id}}}} {{{{index .Config.Labels "{label}"}}}} '
                    f'{{{{index .Config.Labels "{TARGET_LABEL}"}}}} '
                    f'{{{{index .Config.Labels "{VARIANT_LABEL}"}}}}'
                ),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as error:
        raise TargetError("Docker is unavailable") from error
    if inspected.returncode:
        raise TargetError("derived target base image is unavailable")
    fields = inspected.stdout.split()
    if not fields or not fields[0].startswith("sha256:"):
        raise TargetError("derived target base image identity is unavailable")
    warnings: list[dict[str, object]] = []
    if len(fields) != 4:
        return [{"code": "base-image-contract-missing", "severity": "warning"}]
    if fields[1] != expected_identity:
        warnings.append({"code": "base-image-upstream-differs", "severity": "warning"})
    if fields[2] != expected_target:
        warnings.append({"code": "base-image-target-differs", "severity": "warning"})
    if fields[3] != expected_variant:
        warnings.append(
            {
                "actual": fields[3],
                "code": "base-image-variant-differs",
                "expected": expected_variant,
                "severity": "warning",
            }
        )
    return warnings


def prepare(
    target_id: str,
    *,
    source: Path | None,
    image: str,
    build_args: list[str],
    variant: str,
) -> dict[str, object]:
    checked = check(target_id)
    recipe = checked["recipe"]
    assert isinstance(recipe, dict)
    recipe_id = str(checked["target"])
    _, recipe_path, _ = load("targets", target_id)
    root = recipe_path.parent
    dockerfile_name = {
        "decomposition": "Dockerfile",
        "generated": "Dockerfile",
        "nasa-power": "Dockerfile.realistic",
        "era5": "Dockerfile.era5",
    }.get(variant)
    if dockerfile_name is None or not (root / "environment" / dockerfile_name).is_file():
        raise TargetError(f"target variant is unavailable: {target_id}/{variant}")
    dockerfile_text = (root / "environment" / dockerfile_name).read_text(encoding="utf-8")
    needs_source = "target-source/" in dockerfile_text
    verified_blob = None
    if needs_source:
        verified_blob = _verify_source(recipe, source)
    elif source is not None:
        raise TargetError(f"target variant does not accept --source: {target_id}/{variant}")
    resolved_build_args = list(build_args)
    warnings = list(checked.get("warnings", []))
    if variant not in {"decomposition", "generated"} and "ARG BASE_IMAGE" in dockerfile_text:
        base_arguments = [item for item in build_args if item.startswith("BASE_IMAGE=")]
        if len(base_arguments) != 1:
            raise TargetError("derived target preparation requires one BASE_IMAGE argument")
        base_reference = base_arguments[0].split("=", 1)[1]
        label, expected_identity = _implementation_identity(recipe)
        warnings.extend(
            _verify_base_image(
                base_reference,
                label,
                expected_identity,
                expected_target=recipe_id,
                expected_variant=DERIVED_BASE_VARIANTS[variant],
            )
        )
    context = Path(tempfile.mkdtemp(prefix=f"hsb-{recipe_id}-"))
    try:
        for item in (root / "environment").iterdir():
            if item.is_file():
                shutil.copy2(item, context / item.name)
        adapters = root / "adapters"
        for item in adapters.iterdir():
            if item.is_file():
                shutil.copy2(item, context / item.name)
        primary = next(
            (
                item
                for item in adapters.iterdir()
                if item.name in {"adapter.py", "adapter.R", "adapter.jl", "adapter.c", "adapter.sh"}
            ),
            None,
        )
        if primary is not None:
            shutil.copy2(primary, context / primary.name)
        if source is not None and needs_source:
            if verified_blob is not None:
                name, content = verified_blob
                target_source = context / "target-source"
                target_source.mkdir()
                (target_source / name).write_bytes(content)
            else:
                shutil.copytree(
                    source, context / "target-source", ignore=shutil.ignore_patterns(".git")
                )
        command = [
            "docker",
            "build",
            "--file",
            str(context / dockerfile_name),
            "--tag",
            image,
            "--label",
            f"{TARGET_LABEL}={recipe_id}",
            "--label",
            f"{VARIANT_LABEL}={variant}",
        ]
        revision = recipe["revision"]
        assert isinstance(revision, dict)
        for name, value in (
            ("TARGET_COMMIT", revision.get("commit")),
            ("SOURCE_BLOB", revision.get("git_blob")),
            ("TARGET_VERSION", revision.get("version")),
            ("TARGET_PACKAGE", recipe["acquisition"].get("package")),  # type: ignore[union-attr]
            ("TARGET_REPOSITORY", recipe["acquisition"].get("repository")),  # type: ignore[union-attr]
            ("TARGET_SOURCE_SHA256", recipe["acquisition"].get("source_sha256")),  # type: ignore[union-attr]
        ):
            if isinstance(value, str) and f"ARG {name}" in dockerfile_text:
                command += ["--build-arg", f"{name}={value}"]
        for item in resolved_build_args:
            if "=" not in item:
                raise TargetError("build arguments must be NAME=VALUE")
            command += ["--build-arg", item]
        command += [str(context)]
        completed = subprocess.run(command, check=False, stdout=sys.stderr, stderr=sys.stderr)
        if completed.returncode:
            raise TargetError(f"target image build failed with exit {completed.returncode}")
    except FileNotFoundError as error:
        raise TargetError("Docker is unavailable") from error
    finally:
        shutil.rmtree(context, ignore_errors=True)
    inspected = subprocess.run(
        ["docker", "image", "inspect", image, "--format", "{{.Id}}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if inspected.returncode or not inspected.stdout.strip():
        raise TargetError("prepared image identity is unavailable")
    return {
        "exploratory": True,
        "image": image,
        "image_id": inspected.stdout.strip(),
        "warnings": warnings,
        "recipe_sha256": checked["recipe_sha256"],
        "target": recipe_id,
        "variant": variant,
    }

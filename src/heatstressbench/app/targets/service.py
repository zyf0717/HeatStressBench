"""Packaged target recipe checks and directly runnable Docker preparation."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

from heatstressbench.app.catalog import load
from heatstressbench.app.targets.versions import pypi_source_identity, resolve_version
from heatstressbench.errors import TargetError
from heatstressbench.framework.records import (
    canonical_json,
    read_object,
    safe_relative,
    sha256_file,
)

GIT_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
UPSTREAM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?\Z")
TARGET_LABEL = "org.heatstressbench.target"
IMAGE_KIND_LABEL = "org.heatstressbench.image-kind"
_IDENTITY_BUILD_ARGS = {
    "SOURCE_BLOB",
    "TARGET_COMMIT",
    "TARGET_GIT_TREE_SHA1",
    "TARGET_PACKAGE",
    "TARGET_REPOSITORIES",
    "TARGET_REPOSITORY",
    "TARGET_SOURCE_SHA256",
    "TARGET_SOURCE_URL",
    "TARGET_VERSION",
}
_ADAPTER_SUFFIX = {
    "heatmetrics": "R",
    "heatstress": "R",
    "heatstress-r": "R",
    "heatstress-jl": "jl",
    "argonne-liljegren-c": "c",
    "mdljts-wbgt": "R",
    "meteor": "R",
    "kong-huber-pywbgt": "py",
    "kwodzicki-pywbgt": "py",
    "lwbgt": "py",
    "thermofeel": "py",
}


def _shared_adapter_files(root: Path, target_id: str) -> tuple[Path, ...]:
    """One explicit dependency list drives both image identity and build copying."""
    shared = root.parent.parent / "adapter-shared"
    suffix = _ADAPTER_SUFFIX[target_id]
    names = ["adapter-dispatch.sh", f"runner.{suffix}"]
    if suffix == "c":
        names.append("runner.h")
    paths = tuple(shared / name for name in names)
    for path in paths:
        if not path.is_file():
            raise TargetError(f"shared target adapter is unavailable: {path.name}")
    return paths


def _build_context_files(root: Path) -> tuple[Path, ...]:
    return tuple(
        path
        for directory in (root / "environment", root / "adapters")
        for path in sorted(directory.iterdir())
        if path.is_file()
    )


def _build_file_inventory(root: Path) -> list[dict[str, object]]:
    return [
        {
            "path": path.relative_to(root).as_posix(),
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
        }
        for path in _build_context_files(root)
    ]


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


def check(target_id: str, version: str | None = None) -> dict[str, object]:
    resolved = resolve_version(target_id, version)
    recipe = resolved.recipe
    _, path, _ = load("targets", target_id)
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
    if (
        acquisition.get("mode")
        in {"r-cran-exact-version-verify-source", "r-source-archive-exact-version"}
        and resolved.support == "tested"
    ):
        source_sha256 = acquisition.get("source_sha256")
        if not isinstance(source_sha256, str) or SHA256.fullmatch(source_sha256) is None:
            raise TargetError(f"target source digest is invalid: {target_id}")
    if acquisition.get("mode") == "r-cran-exact-version-verify-source":
        repositories = acquisition.get("repositories")
        source_url = acquisition.get("source_url")
        if (
            not isinstance(repositories, list)
            or not repositories
            or not all(
                isinstance(repository, str)
                and repository.startswith("https://")
                and "," not in repository
                for repository in repositories
            )
        ):
            raise TargetError(f"target R repositories are invalid: {target_id}")
        if source_url is not None and (
            not isinstance(source_url, str)
            or not source_url.startswith("https://")
            or any(character in source_url for character in ("'", '"', "\n", "\r"))
        ):
            raise TargetError(f"target R source URL is invalid: {target_id}")
    if acquisition.get("mode") == "r-source-archive-exact-version":
        source_url = acquisition.get("source_url")
        if (
            not isinstance(source_url, str)
            or not source_url.startswith("https://")
            or any(character in source_url for character in ("'", '"', "\n", "\r"))
        ):
            raise TargetError(f"target R source URL is invalid: {target_id}")
    if runtime_path.is_file():
        runtime = read_object(runtime_path)
        if runtime.get("informational") is not True or not isinstance(runtime.get("tested"), dict):
            warnings.append({"code": "runtime-documentation-invalid", "severity": "warning"})
    else:
        warnings.append({"code": "runtime-documentation-missing", "severity": "warning"})
    recipe_id = recipe.get("id")
    if not isinstance(recipe_id, str) or not recipe_id:
        raise TargetError(f"target recipe ID is invalid: {target_id}")
    files = _build_file_inventory(root)
    files.extend(
        {
            "path": f"adapter-shared/{path.name}",
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
        }
        for path in _shared_adapter_files(root, target_id)
    )
    return {
        "files": sorted(files, key=lambda item: str(item["path"])),
        "recipe": recipe,
        "recipe_sha256": sha256(canonical_json(recipe)).hexdigest(),
        "target": recipe_id,
        "upstream": upstream_identity(recipe),
        "version": {
            "catalogue_path": f"targets/{target_id}/versions.yaml",
            "catalogue_sha256": resolved.catalogue_sha256,
            "entry_sha256": resolved.entry_sha256,
            "adapter_profile": resolved.adapter_profile,
            "requested": resolved.requested,
            "resolved": resolved.resolved,
            "support": resolved.support,
            "source": resolved.source,
            "tested": resolved.tested,
        },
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
        tree = subprocess.run(
            ["git", "-C", str(source), "rev-parse", f"{commit}^{{tree}}"],
            check=False,
            capture_output=True,
            text=True,
        )
        if tree.returncode or tree.stdout.strip() != revision.get("source_tree"):
            raise TargetError("target source Git tree differs")
        return Path(relative).name, extracted.stdout
    result = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or result.stdout.strip() != revision.get("commit"):
        raise TargetError("target source commit differs")
    tree = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD^{tree}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if tree.returncode != 0 or tree.stdout.strip() != revision.get("source_tree"):
        raise TargetError("target source Git tree differs")
    return None


def prepare(
    target_id: str,
    *,
    version: str | None = None,
    source: Path | None,
    image: str,
    build_args: list[str],
    source_artifact: dict[str, str] | None = None,
) -> dict[str, object]:
    checked = check(target_id, version)
    recipe = checked["recipe"]
    assert isinstance(recipe, dict)
    acquisition = recipe.get("acquisition")
    revision = recipe.get("revision")
    dynamic_build_args: list[str] = []
    if source_artifact is not None:
        artifact_sha256 = source_artifact.get("sha256")
        artifact_url = source_artifact.get("url")
        if (
            not isinstance(artifact_sha256, str)
            or SHA256.fullmatch(artifact_sha256) is None
            or not isinstance(artifact_url, str)
            or not artifact_url.startswith("https://")
        ):
            raise TargetError("resolved target source artifact is invalid")
        dynamic_build_args = [
            f"TARGET_SOURCE_SHA256={artifact_sha256}",
            f"TARGET_SOURCE_URL={artifact_url}",
        ]
    elif (
        isinstance(acquisition, dict)
        and acquisition.get("mode") == "pypi-exact-version"
        and not isinstance(acquisition.get("source_sha256"), str)
        and isinstance(revision, dict)
    ):
        source_identity = pypi_source_identity(
            str(acquisition.get("package")), str(revision.get("version"))
        )
        dynamic_build_args = [
            f"TARGET_SOURCE_SHA256={source_identity['sha256']}",
            f"TARGET_SOURCE_URL={source_identity['url']}",
        ]
    recipe_id = str(checked["target"])
    _, recipe_path, _ = load("targets", target_id)
    root = recipe_path.parent
    dockerfile_name = "Dockerfile"
    dockerfile_text = (root / "environment" / dockerfile_name).read_text(encoding="utf-8")
    needs_source = "target-source/" in dockerfile_text
    verified_blob = None
    if needs_source:
        verified_blob = _verify_source(recipe, source)
    elif source is not None:
        raise TargetError(f"target does not accept --source: {target_id}")
    resolved_build_args = [*build_args, *dynamic_build_args]
    warnings = list(checked.get("warnings", []))
    context = Path(tempfile.mkdtemp(prefix=f"hsb-{recipe_id}-"))
    try:
        for item in _build_context_files(root):
            shutil.copy2(item, context / item.name)
        for item in _shared_adapter_files(root, target_id):
            shutil.copy2(item, context / item.name)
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
            f"{IMAGE_KIND_LABEL}=normal",
        ]
        revision = recipe["revision"]
        assert isinstance(revision, dict)
        for name, value in (
            ("TARGET_COMMIT", revision.get("commit")),
            ("TARGET_GIT_TREE_SHA1", revision.get("git_tree_sha1")),
            ("SOURCE_BLOB", revision.get("git_blob")),
            ("TARGET_VERSION", revision.get("version")),
            ("TARGET_PACKAGE", recipe["acquisition"].get("package")),  # type: ignore[union-attr]
            ("TARGET_REPOSITORY", recipe["acquisition"].get("repository")),  # type: ignore[union-attr]
            ("TARGET_SOURCE_SHA256", recipe["acquisition"].get("source_sha256")),  # type: ignore[union-attr]
            ("TARGET_SOURCE_URL", recipe["acquisition"].get("source_url")),  # type: ignore[union-attr]
            (
                "TARGET_REPOSITORIES",
                ",".join(recipe["acquisition"].get("repositories", [])),  # type: ignore[union-attr]
            ),
        ):
            if isinstance(value, str) and f"ARG {name}" in dockerfile_text:
                command += ["--build-arg", f"{name}={value}"]
        for item in resolved_build_args:
            if "=" not in item:
                raise TargetError("build arguments must be NAME=VALUE")
            if item.split("=", 1)[0] in _IDENTITY_BUILD_ARGS and item in build_args:
                raise TargetError("build arguments must not override target identity")
            command += ["--build-arg", item]
        command += [str(context)]
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as build_log:
            completed = subprocess.run(
                command,
                check=False,
                stdout=build_log,
                stderr=subprocess.STDOUT,
            )
            if completed.returncode:
                build_log.seek(0)
                lines = build_log.read().splitlines()
                excerpt = "\n".join(lines[-40:]).strip()
                detail = f"\nDocker build output (last 40 lines):\n{excerpt}" if excerpt else ""
                raise TargetError(
                    f"target image build failed: {target_id} (exit {completed.returncode}){detail}"
                )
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
        "image": image,
        "image_id": inspected.stdout.strip(),
        "warnings": warnings,
        "recipe_sha256": checked["recipe_sha256"],
        "target": recipe_id,
        "image_kind": "normal",
    }

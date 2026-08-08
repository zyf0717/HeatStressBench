from __future__ import annotations

import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from heatstressbench.app import targets
from heatstressbench.errors import TargetError


def test_single_blob_source_uses_canonical_git_bytes(monkeypatch, tmp_path: Path) -> None:
    content = b"#!/bin/sh\ncanonical bytes\n"
    commit = "a" * 40
    blob = "b" * 40
    recipe = {
        "acquisition": {"mode": "git-fetch-exact-commit-verify-single-blob"},
        "revision": {
            "commit": commit,
            "file_sha256": sha256(content).hexdigest(),
            "git_blob": blob,
            "path": "src/source.c",
        },
    }
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        commands.append(command)
        if command[-3:-1] == ["cat-file", "blob"]:
            return subprocess.CompletedProcess(command, 0, content, b"")
        return subprocess.CompletedProcess(command, 0, f"{blob}\n", "")

    monkeypatch.setattr(targets.subprocess, "run", run)

    assert targets._verify_source(recipe, tmp_path) == ("source.c", content)
    assert commands == [
        ["git", "-C", str(tmp_path), "rev-parse", f"{commit}:src/source.c"],
        ["git", "-C", str(tmp_path), "cat-file", "blob", blob],
    ]


@pytest.mark.parametrize(
    ("recipe", "expected"),
    [
        (
            {
                "acquisition": {"mode": "pypi-exact-version", "package": "pywbgt"},
                "revision": {"version": "3.0.7"},
            },
            {"kind": "package-version", "name": "pywbgt", "value": "3.0.7"},
        ),
        (
            {
                "acquisition": {"mode": "r-github-exact-commit", "repository": "a/repo"},
                "revision": {"commit": "a" * 40},
            },
            {"kind": "git-commit", "name": "a/repo", "value": "a" * 40},
        ),
        (
            {
                "acquisition": {"mode": "git-fetch-exact-commit-verify-single-blob"},
                "revision": {"file_sha256": "b" * 64},
            },
            {"kind": "source-file-sha256", "value": "b" * 64},
        ),
    ],
)
def test_normalizes_upstream_identity(recipe: dict[str, object], expected: dict[str, str]) -> None:
    assert targets.upstream_identity(recipe) == expected


@pytest.mark.parametrize(
    "recipe",
    [
        {"acquisition": {"mode": "custom"}, "revision": {}},
        {
            "acquisition": {"mode": "custom"},
            "revision": {"version": "1", "commit": "a" * 40},
        },
        {
            "acquisition": {"mode": "r-github-exact-commit"},
            "revision": {"commit": "A" * 40},
        },
        {
            "acquisition": {"mode": "pypi-exact-version"},
            "revision": {"version": ""},
        },
        {
            "acquisition": {"mode": "git-fetch-exact-commit-verify-single-blob"},
            "revision": {"file_sha256": "a" * 63},
        },
    ],
)
def test_rejects_malformed_or_ambiguous_upstream_identity(recipe: dict[str, object]) -> None:
    with pytest.raises(TargetError, match="upstream implementation identity"):
        targets.upstream_identity(recipe)


def test_package_prepare_passes_only_upstream_package_identity(monkeypatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    result = targets.prepare(
        "pywbgt", source=None, image="hsb/pywbgt:test", build_args=[], variant="generated"
    )
    build = next(command for command in commands if command[:2] == ["docker", "build"])
    recipe = targets.check("pywbgt")["recipe"]
    assert f"TARGET_PACKAGE={recipe['acquisition']['package']}" in build
    assert f"TARGET_VERSION={recipe['revision']['version']}" in build
    assert not any("TARGET_COMMIT=" in argument for argument in build)
    assert not any("TARGET_SHA256=" in argument for argument in build)
    assert not any("PYTHON_IMAGE=" in argument for argument in build)
    assert f"{targets.TARGET_LABEL}=pywbgt" in build
    assert f"{targets.VARIANT_LABEL}=generated" in build
    assert result["image_id"] == "sha256:" + "a" * 64


def test_ecosystem_package_targets_do_not_require_source(monkeypatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    for target in ("heatstress", "heatstress-r", "heatstress-jl"):
        targets.prepare(
            target, source=None, image=f"hsb/{target}:test", build_args=[], variant="generated"
        )

    builds = [command for command in commands if command[:2] == ["docker", "build"]]
    assert len(builds) == 3


def test_r_repository_prepare_passes_only_package_version(monkeypatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    targets.prepare(
        "heatstress-r",
        source=None,
        image="hsb/heatstress-r:test",
        build_args=[],
        variant="generated",
    )
    build = next(command for command in commands if command[:2] == ["docker", "build"])
    recipe = targets.check("heatstress-r")["recipe"]
    assert f"TARGET_PACKAGE={recipe['acquisition']['package']}" in build
    assert f"TARGET_VERSION={recipe['revision']['version']}" in build
    assert f"TARGET_SOURCE_SHA256={recipe['acquisition']['source_sha256']}" in build
    assert not any("TARGET_COMMIT=" in argument for argument in build)
    assert not any("TARGET_REPOSITORY=" in argument for argument in build)


def test_package_targets_have_one_upstream_pin() -> None:
    for target in ("heatstress",):
        assert set(targets.check(target)["recipe"]["revision"]) == {"commit"}
    for target in ("heatstress-r", "heatstress-jl", "pywbgt", "thermofeel"):
        assert set(targets.check(target)["recipe"]["revision"]) == {"version"}


def test_all_packaged_targets_have_one_normalized_upstream_identity() -> None:
    expected = {
        "heatstress": "git-commit",
        "heatstress-r": "package-version",
        "heatstress-jl": "package-version",
        "liljegren-c": "source-file-sha256",
        "pywbgt": "package-version",
        "thermofeel": "package-version",
    }
    assert {target: targets.check(target)["upstream"]["kind"] for target in expected} == expected


def test_derived_prepare_verifies_upstream_identity(monkeypatch) -> None:
    commands: list[list[str]] = []
    recipe = targets.check("heatstress-r")["recipe"]

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            if "index .Config.Labels" in command[-1]:
                output = (
                    f"sha256:{'b' * 64} {recipe['revision']['version']} heatstress-r generated\n"
                )
            else:
                output = "sha256:" + "a" * 64 + "\n"
            return subprocess.CompletedProcess(command, 0, output, "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    targets.prepare(
        "heatstress-r",
        source=None,
        image="hsb/heatstress-r:test-realistic",
        build_args=["BASE_IMAGE=hsb/heatstress-r:test"],
        variant="nasa-power",
    )
    build = next(command for command in commands if command[:2] == ["docker", "build"])
    inspect = next(
        command
        for command in commands
        if command[:3] == ["docker", "image", "inspect"] and "index .Config.Labels" in command[-1]
    )
    assert "org.opencontainers.image.version" in inspect[-1]
    assert targets.TARGET_LABEL in inspect[-1]
    assert targets.VARIANT_LABEL in inspect[-1]
    assert "BASE_IMAGE=hsb/heatstress-r:test" in build


@pytest.mark.parametrize(
    ("base_target", "base_variant", "message"),
    [
        ("pywbgt", "generated", "different target"),
        ("heatstress-r", "nasa-power", "variant must be generated"),
    ],
)
def test_derived_prepare_warns_about_incompatible_base_contract(
    monkeypatch, base_target: str, base_variant: str, message: str
) -> None:
    recipe = targets.check("heatstress-r")["recipe"]

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        output = f"sha256:{'b' * 64} {recipe['revision']['version']} {base_target} {base_variant}\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    result = targets.prepare(
        "heatstress-r",
        source=None,
        image="hsb/heatstress-r:test-realistic",
        build_args=["BASE_IMAGE=hsb/heatstress-r:test"],
        variant="nasa-power",
    )
    warning_codes = {warning["code"] for warning in result["warnings"]}
    expected = "base-image-target-differs" if "target" in message else "base-image-variant-differs"
    assert expected in warning_codes

from __future__ import annotations

import subprocess

from heatstressbench.app import targets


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
    assert not any("TARGET_COMMIT=" in argument for argument in build)
    assert not any("TARGET_REPOSITORY=" in argument for argument in build)


def test_package_targets_have_one_upstream_pin() -> None:
    for target in ("heatstress",):
        assert set(targets.check(target)["recipe"]["revision"]) == {"commit"}
    for target in ("heatstress-r", "heatstress-jl", "pywbgt", "thermofeel"):
        assert set(targets.check(target)["recipe"]["revision"]) == {"version"}


def test_derived_prepare_verifies_upstream_identity(monkeypatch) -> None:
    commands: list[list[str]] = []
    recipe = targets.check("heatstress-r")["recipe"]

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            if "index .Config.Labels" in command[-1]:
                output = f"sha256:{'b' * 64} {recipe['revision']['version']}\n"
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
    assert "BASE_IMAGE=hsb/heatstress-r:test" in build

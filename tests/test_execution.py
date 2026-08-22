from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from heatstressbench.errors import ExecutionError
from heatstressbench.framework.execution import (
    container_command,
    inspect_image,
    remove_tree,
    resolve_image_identity,
    run_process,
    stage_container_input,
)


def test_remove_tree_handles_read_only_files(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    staged = root / "input.csv"
    staged.write_text("input\n", encoding="ascii")
    staged.chmod(0o444)

    remove_tree(root)

    assert not root.exists()


def test_container_command_enforces_isolation(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    configuration = tmp_path / "configuration.json"
    output = tmp_path / "output"
    output.mkdir()
    command = container_command(
        image="sha256:" + "1" * 64,
        image_id="sha256:" + "1" * 64,
        workload=workload,
        output=output,
        run_config=configuration,
        target="heatstress",
        cycles=2,
        name="hsb-test",
        cpu=3,
        environment={"HSB_DIAGNOSTICS": "1"},
        purpose="comparison",
    )
    joined = " ".join(command)
    assert "--network=none" in command
    assert "--read-only" in command
    assert "--cap-drop=ALL" in command
    assert "--security-opt=no-new-privileges" in command
    assert "--cpuset-cpus 3" in joined
    assert "HSB_DIAGNOSTICS=1" in command
    assert "dst=/input/workload.csv,readonly" in joined
    assert "dst=/input/run-config.json,readonly" in joined
    assert str(Path.cwd()) not in joined


def test_container_command_requires_content_addressed_image_identity(tmp_path: Path) -> None:
    with pytest.raises(ExecutionError, match="image identity"):
        container_command(
            image="hsb/heatstress:test",
            image_id="hsb/heatstress:test",
            workload=tmp_path / "workload.csv",
            output=tmp_path / "output",
            run_config=tmp_path / "configuration.json",
            target="heatstress",
            cycles=1,
            name="hsb-test",
            cpu=None,
            purpose="comparison",
        )


def test_resolves_tag_and_stages_readable_input(tmp_path: Path, monkeypatch) -> None:
    identity = "sha256:" + "a" * 64
    inspected = [{"Id": identity, "Os": "linux", "Architecture": "amd64"}]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(inspected)),
    )
    assert resolve_image_identity("hsb/example:test") == identity
    source = tmp_path / "private.csv"
    source.write_text("value\n1\n", encoding="ascii")
    source.chmod(0o600)
    staged = stage_container_input(source, tmp_path / "staged/input.csv")
    assert staged.read_bytes() == source.read_bytes()
    assert staged.stat().st_mode & 0o777 == 0o444


@pytest.mark.parametrize(("architecture", "variant"), [("amd64", None), ("arm64", "v8")])
def test_inspects_image_platform(monkeypatch, architecture: str, variant: str | None) -> None:
    identity = "sha256:" + "b" * 64
    stdout = json.dumps(
        [{"Id": identity, "Os": "linux", "Architecture": architecture, "Variant": variant}]
    )
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=stdout)
    )
    assert inspect_image("hsb/example:test") == {
        "reference": "hsb/example:test",
        "resolved_id": identity,
        "platform": {"os": "linux", "architecture": architecture, "variant": variant},
    }


@pytest.mark.parametrize(
    "stdout",
    [
        "not-json",
        "[]",
        "[{}, {}]",
        '[{"Id":"sha256:bad","Os":"linux","Architecture":"amd64"}]',
        '[{"Id":"sha256:' + "a" * 64 + '","Os":"linux","Architecture":"amd64","Variant":""}]',
    ],
)
def test_rejects_malformed_image_inspection(monkeypatch, stdout: str) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=stdout),
    )
    with pytest.raises(ExecutionError, match="identity is unavailable"):
        inspect_image("hsb/example:test")


def test_timeout_exposes_cleanup_failure(monkeypatch) -> None:
    calls = 0

    def execute(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(["docker"], 1)
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(subprocess, "run", execute)
    result = run_process(["docker", "run"], 1, "hsb-timeout")
    assert result.returncode == 124
    assert result.timed_out is True
    assert result.cleanup_returncode == 7

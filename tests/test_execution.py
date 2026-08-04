from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from heatstressbench.framework.execution import (
    container_command,
    resolve_image_identity,
    run_process,
    stage_container_input,
)


def test_container_command_enforces_isolation(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    configuration = tmp_path / "run.json"
    output = tmp_path / "output"
    output.mkdir()
    command = container_command(
        image="sha256:" + "1" * 64,
        workload=workload,
        output=output,
        run_config=configuration,
        cycles=2,
        name="hsb-test",
        cpu=3,
    )
    joined = " ".join(command)
    assert "--network=none" in command
    assert "--read-only" in command
    assert "--cap-drop=ALL" in command
    assert "--security-opt=no-new-privileges" in command
    assert "--cpuset-cpus 3" in joined
    assert "dst=/input/workload.csv,readonly" in joined
    assert "dst=/input/run-config.json,readonly" in joined
    assert str(Path.cwd()) not in joined


def test_resolves_tag_and_stages_readable_input(tmp_path: Path, monkeypatch) -> None:
    identity = "sha256:" + "a" * 64
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=identity + "\n"),
    )
    assert resolve_image_identity("hsb/example:test") == identity
    source = tmp_path / "private.csv"
    source.write_text("value\n1\n", encoding="ascii")
    source.chmod(0o600)
    staged = stage_container_input(source, tmp_path / "staged/input.csv")
    assert staged.read_bytes() == source.read_bytes()
    assert staged.stat().st_mode & 0o777 == 0o444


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

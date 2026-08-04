from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from heatstressbench.framework.execution import container_command, run_process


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

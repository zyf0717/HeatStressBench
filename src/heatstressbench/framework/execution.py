"""Minimal isolated process execution helpers."""

from __future__ import annotations

import math
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.errors import ExecutionError


@dataclass(frozen=True, slots=True)
class Measurement:
    duration_ns: int
    returncode: int
    timed_out: bool
    cleanup_returncode: int | None = None


def cyclic_orders(targets: tuple[str, ...], rounds: int) -> tuple[tuple[str, ...], ...]:
    if not targets or len(set(targets)) != len(targets) or rounds < 1:
        raise ExecutionError("schedule requires distinct targets and positive rounds")
    return tuple(
        tuple(targets[(position + index) % len(targets)] for position in range(len(targets)))
        for index in range(rounds)
    )


def common_timeout(calibration_ns: list[int]) -> int:
    if not calibration_ns or any(value < 0 for value in calibration_ns):
        raise ExecutionError("calibration durations are unavailable")
    return max(300, math.ceil(5 * max(calibration_ns) / 1_000_000_000))


def container_command(
    *,
    image: str,
    workload: Path,
    output: Path,
    run_config: Path,
    cycles: int,
    name: str,
    cpu: int | None,
    user: str | None = None,
) -> list[str]:
    command = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,mode=1777",
    ]
    if cpu is not None:
        command += ["--cpuset-cpus", str(cpu)]
    if user:
        command += ["--user", user]
    command += [
        "--mount",
        f"type=bind,src={workload.resolve()},dst=/input/workload.csv,readonly",
        "--mount",
        f"type=bind,src={run_config.resolve()},dst=/input/run-config.json,readonly",
        "--mount",
        f"type=bind,src={output.resolve()},dst=/output",
        "--env",
        "HOME=/tmp",
        "--env",
        "LANG=C.UTF-8",
        "--env",
        "TZ=UTC",
        "--env",
        f"HSB_IMAGE_ID={image}",
        image,
        "/input/workload.csv",
        "/output",
        str(cycles),
        "/input/run-config.json",
    ]
    return command


def run_process(command: list[str], timeout_seconds: int, container_name: str) -> Measurement:
    started = time.monotonic_ns()
    try:
        result = subprocess.run(
            command,
            check=False,
            timeout=timeout_seconds,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        return Measurement(time.monotonic_ns() - started, result.returncode, False)
    except subprocess.TimeoutExpired:
        cleanup = subprocess.run(
            ["docker", "rm", "-f", container_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return Measurement(time.monotonic_ns() - started, 124, True, cleanup.returncode)

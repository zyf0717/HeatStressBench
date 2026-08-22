"""Minimal isolated process execution helpers."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.errors import ExecutionError


@dataclass(frozen=True, slots=True)
class Measurement:
    duration_ns: int
    returncode: int
    timed_out: bool
    cleanup_returncode: int | None = None


_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
_PLATFORM_VALUE = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")


def remove_tree(path: Path) -> None:
    """Remove a tree, retrying read-only entries staged for containers."""

    def retry_read_only(
        function: object, name: str, error: tuple[object, BaseException, object]
    ) -> None:
        if not isinstance(error[1], PermissionError):
            raise error[1]
        os.chmod(name, stat.S_IRWXU)
        function(name)  # type: ignore[operator]

    with suppress(FileNotFoundError):
        shutil.rmtree(path, onerror=retry_read_only)


def inspect_image(image: str) -> dict[str, object]:
    """Return Docker's immutable image identity and execution platform."""

    try:
        inspected = subprocess.run(
            ["docker", "image", "inspect", image],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as error:
        raise ExecutionError("Docker is unavailable") from error
    try:
        records = json.loads(inspected.stdout)
    except json.JSONDecodeError as error:
        raise ExecutionError(f"Docker image identity is unavailable: {image}") from error
    if inspected.returncode or not isinstance(records, list) or len(records) != 1:
        raise ExecutionError(f"Docker image identity is unavailable: {image}")
    record = records[0]
    if not isinstance(record, dict):
        raise ExecutionError(f"Docker image identity is unavailable: {image}")
    identity = record.get("Id")
    operating_system = record.get("Os")
    architecture = record.get("Architecture")
    variant = record.get("Variant")
    if (
        not isinstance(identity, str)
        or _IMAGE_ID.fullmatch(identity) is None
        or not isinstance(operating_system, str)
        or _PLATFORM_VALUE.fullmatch(operating_system) is None
        or not isinstance(architecture, str)
        or _PLATFORM_VALUE.fullmatch(architecture) is None
        or (
            variant is not None
            and (not isinstance(variant, str) or _PLATFORM_VALUE.fullmatch(variant) is None)
        )
    ):
        raise ExecutionError(f"Docker image identity is unavailable: {image}")
    return {
        "reference": image,
        "resolved_id": identity,
        "platform": {
            "os": operating_system,
            "architecture": architecture,
            "variant": variant,
        },
    }


def resolve_image_identity(image: str) -> str:
    """Return Docker's immutable identity for a tag or existing image ID."""

    return str(inspect_image(image)["resolved_id"])


def stage_container_input(source: Path, destination: Path) -> Path:
    """Copy an input to a container-readable, immutable staging path."""

    source = source.resolve()
    if not source.is_file() or source.is_symlink():
        raise ExecutionError(f"container input is unavailable: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(0o444)
    return destination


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
    image_id: str,
    workload: Path,
    output: Path,
    run_config: Path,
    target: str,
    cycles: int,
    name: str,
    cpu: int | None,
    environment: dict[str, str] | None = None,
    purpose: str,
) -> list[str]:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", target):
        raise ExecutionError(f"container target identity is invalid: {target}")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        raise ExecutionError("container image identity is invalid")
    if purpose not in {"comparison", "decomposition", "performance"}:
        raise ExecutionError(f"container run purpose is invalid: {purpose}")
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
    for name, value in sorted((environment or {}).items()):
        command += ["--env", f"{name}={value}"]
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
        f"HSB_IMAGE_ID={image_id}",
        image,
        "/input/workload.csv",
        "/output",
        target,
        purpose,
        str(cycles),
        "/input/run-config.json",
    ]
    return command


def run_process(
    command: list[str],
    timeout_seconds: int,
    container_name: str,
    *,
    log_path: Path | None = None,
) -> Measurement:
    started = time.monotonic_ns()
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
    context = log_path.open("ab") if log_path is not None else nullcontext(sys.stderr)
    try:
        with context as output:
            result = subprocess.run(
                command,
                check=False,
                timeout=timeout_seconds,
                stdout=output,
                stderr=output,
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

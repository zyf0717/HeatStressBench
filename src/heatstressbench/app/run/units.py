"""One container invocation boundary shared by every run purpose."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.contracts import RunPurpose
from heatstressbench.app.results import ArtifactRecord, bind_adapter_output
from heatstressbench.errors import ExecutionError
from heatstressbench.framework.execution import Measurement, container_command, run_process
from heatstressbench.framework.records import read_object

_LILJEGREN_C_DT_ENVIRONMENT = "HSB_LILJEGREN_C_VERTICAL_TEMPERATURE_DIFFERENCE_C"


@dataclass(frozen=True, slots=True)
class ExecutionUnit:
    target: str
    purpose: RunPurpose
    image_id: str
    workload: Path
    output: Path
    configuration: Path
    configuration_sha256: str
    cycles: int
    timeout_seconds: int
    container_name: str
    log_path: Path
    cpu: int | None = None
    environment: dict[str, str] | None = None
    runner: Callable[..., Measurement] = run_process


@dataclass(frozen=True, slots=True)
class UnitExecution:
    measurement: Measurement
    artifact: ArtifactRecord | None


def _execution_environment(unit: ExecutionUnit) -> dict[str, str] | None:
    environment = dict(unit.environment or {})
    if unit.target != "liljegren-c":
        return environment or None
    configuration = read_object(unit.configuration)
    if configuration.get("mode") != "native-use":
        return environment or None
    native_controls = configuration.get("native_controls")
    if not isinstance(native_controls, dict):
        raise ExecutionError("Liljegren C vertical temperature control differs")
    value = native_controls.get("vertical_temperature_difference_c")
    if not isinstance(value, str):
        raise ExecutionError("Liljegren C vertical temperature control differs")
    environment[_LILJEGREN_C_DT_ENVIRONMENT] = value
    return environment


def execute_unit(unit: ExecutionUnit) -> UnitExecution:
    """Execute, check, and bind one purpose-specific target artifact."""

    measurement = unit.runner(
        container_command(
            image=unit.image_id,
            image_id=unit.image_id,
            workload=unit.workload,
            output=unit.output,
            run_config=unit.configuration,
            target=unit.target,
            cycles=unit.cycles,
            name=unit.container_name,
            cpu=unit.cpu,
            environment=_execution_environment(unit),
            purpose=unit.purpose,
        ),
        unit.timeout_seconds,
        unit.container_name,
        log_path=unit.log_path,
    )
    if measurement.returncode or measurement.cleanup_returncode not in {None, 0}:
        return UnitExecution(measurement, None)
    artifact = bind_adapter_output(
        unit.output,
        target=unit.target,
        cycles=unit.cycles,
        configuration_sha256=unit.configuration_sha256,
        image_id=unit.image_id,
        purpose=unit.purpose,
        workload=unit.workload,
    )
    return UnitExecution(measurement, artifact)

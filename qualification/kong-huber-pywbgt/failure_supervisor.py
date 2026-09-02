"""Exercise mixed valid/invalid target calls behind subprocess boundaries."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

CASES = (
    (300.0, 50.0, 101000.0, 2.0, 500.0, 0.5, 0.7),
    (float("nan"), 50.0, 101000.0, 2.0, 500.0, 0.5, 0.7),
    (310.0, 0.001, 70000.0, 0.0, 0.0, 0.0, 0.0),
    (320.0, 99.999, 105000.0, 0.000001, 900.0, 0.8, 0.9),
    (305.0, 50.0, 101000.0, 10.0, 0.0, 0.0, 0.0),
    (295.0, 50.0, 101000.0, 2.0, 1.0, 0.0, 0.01),
    (315.0, 50.0, 101000.0, 2.0, 1200.0, 0.9, 0.95),
)


def worker(indices: list[int], destination: Path) -> None:
    import WBGT

    columns = tuple(
        np.ascontiguousarray([CASES[index][column] for index in indices], dtype=np.float64).reshape(
            (-1, 1, 1)
        )
        for column in range(7)
    )
    values = np.asarray(WBGT.WBGT_Liljegren(*columns, False)).reshape(-1)
    destination.write_text(
        json.dumps(
            {
                "finite": np.isfinite(values).tolist(),
                "indices": indices,
                "output_k": [float(value) if np.isfinite(value) else None for value in values],
                "output_shape": list(np.asarray(values).shape),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="ascii",
    )


def invoke(indices: list[int], directory: Path, attempts: list[dict[str, object]]) -> bool:
    destination = directory / ("worker-" + "-".join(str(index) for index in indices) + ".json")
    command = [sys.executable, __file__, "worker", json.dumps(indices), str(destination)]
    for attempt in (1, 2):
        completed = subprocess.run(command, capture_output=True, text=True)
        attempts.append(
            {
                "attempt": attempt,
                "indices": indices,
                "returncode": completed.returncode,
                "stderr": completed.stderr,
                "stdout": completed.stdout,
            }
        )
        if completed.returncode == 0:
            return True
    return False


def isolate(
    indices: list[int],
    directory: Path,
    attempts: list[dict[str, object]],
    irrecoverable: list[int],
) -> None:
    if invoke(indices, directory, attempts):
        return
    if len(indices) == 1:
        irrecoverable.extend(indices)
        return
    midpoint = len(indices) // 2
    isolate(indices[:midpoint], directory, attempts, irrecoverable)
    isolate(indices[midpoint:], directory, attempts, irrecoverable)


def supervise(output: Path) -> None:
    worker_directory = output.parent / "failure-workers"
    worker_directory.mkdir(exist_ok=True)
    attempts: list[dict[str, object]] = []
    irrecoverable: list[int] = []
    isolate(list(range(len(CASES))), worker_directory, attempts, irrecoverable)
    output.write_text(
        json.dumps(
            {
                "attempts": attempts,
                "case_count": len(CASES),
                "irrecoverable_indices": irrecoverable,
                "worker_directory": str(worker_directory),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="ascii",
    )


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "worker":
        worker(json.loads(sys.argv[2]), Path(sys.argv[3]))
    else:
        supervise(Path(sys.argv[1]))


if __name__ == "__main__":
    main()

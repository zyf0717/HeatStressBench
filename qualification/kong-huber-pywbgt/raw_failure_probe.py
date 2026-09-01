"""Direct mixed-vector failure probe, intentionally outside adapter validation."""

from __future__ import annotations

import json
import sys

import numpy as np
import WBGT


def main() -> None:
    output = sys.argv[1]
    tas = np.asarray([300.0, np.nan, 310.0, 320.0, 305.0, 295.0, 315.0])
    humidity = np.asarray([50.0, 50.0, 0.001, 99.999, 50.0, 50.0, 50.0])
    pressure = np.asarray([101000.0, 101000.0, 70000.0, 105000.0, 101000.0, 101000.0, 101000.0])
    wind = np.asarray([2.0, 2.0, 0.0, 0.000001, 10.0, 2.0, 2.0])
    solar = np.asarray([500.0, 500.0, 0.0, 900.0, 0.0, 1.0, 1200.0])
    direct = np.asarray([0.5, 0.5, 0.0, 0.8, 0.0, 0.0, 0.9])
    cosine = np.asarray([0.7, 0.7, 0.0, 0.9, 0.0, 0.01, 0.95])
    record: dict[str, object]
    try:
        result = np.asarray(
            WBGT.WBGT_Liljegren(
                tas, humidity, pressure, wind, solar, direct, cosine, False
            )
        )
        record = {
            "exception": None,
            "finite": np.isfinite(result).tolist(),
            "output": [None if not np.isfinite(value) else float(value) for value in result],
            "shape": list(result.shape),
        }
    except Exception as error:
        record = {"exception": f"{type(error).__name__}: {error}"}
    with open(output, "w", encoding="ascii") as stream:
        json.dump(record, stream, indent=2, sort_keys=True)
        stream.write("\n")


if __name__ == "__main__":
    main()

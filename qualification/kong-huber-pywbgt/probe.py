"""Import, API, solar, timestamp, and wind-height qualification probes."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import os
import platform
import subprocess
import sys
from pathlib import Path

import coszenith
import numpy as np
import WBGT

SYMBOLS = {
    "WBGT": ("WBGT_Liljegren", "Tg_Liljegren", "Tnwb_Liljegren", "fdir"),
    "coszenith": ("cosza", "coszda"),
}


def array_case(name: str, array: np.ndarray) -> dict[str, object]:
    inputs = [np.asarray(array) for _ in range(7)]
    inputs[0] = np.asarray(array) + 300.0
    inputs[1] = np.asarray(array) + 50.0
    inputs[2] = np.asarray(array) + 101000.0
    inputs[3] = np.asarray(array) + 2.0
    inputs[4] = np.asarray(array) + 500.0
    inputs[5] = np.asarray(array) + 0.5
    inputs[6] = np.asarray(array) + 0.7
    try:
        values = WBGT.WBGT_Liljegren(*inputs, False)
        result = np.asarray(values)
        repeated = np.asarray(WBGT.WBGT_Liljegren(*inputs, False))
        return {
            "accepted": True,
            "contiguous": bool(np.asarray(array).flags.c_contiguous),
            "deterministic_rerun": bool(np.array_equal(result, repeated, equal_nan=True)),
            "input_dtype": str(array.dtype),
            "input_shape": list(array.shape),
            "name": name,
            "output_dtype": str(result.dtype),
            "output_shape": list(result.shape),
        }
    except Exception as error:
        return {
            "accepted": False,
            "error": f"{type(error).__name__}: {error}",
            "input_dtype": str(array.dtype),
            "input_shape": list(array.shape),
            "name": name,
        }


def solar_case(name: str, dates: np.ndarray, latitude_deg: float, longitude_deg: float):
    latitude = np.ascontiguousarray([[math.radians(latitude_deg)]], dtype=np.float64)
    longitude = np.ascontiguousarray([[math.radians(longitude_deg)]], dtype=np.float64)
    cza = np.asarray(coszenith.cosza(dates, latitude, longitude, 1.0)).reshape(-1)
    czda = np.asarray(coszenith.coszda(dates, latitude, longitude, 1.0)).reshape(-1)
    solar = np.where(czda > 0.0, 800.0 * czda, 0.0).reshape((-1, 1, 1))
    fdir = np.asarray(
        WBGT.fdir(cza.reshape((-1, 1, 1)), czda.reshape((-1, 1, 1)), solar, dates)
    ).reshape(-1)
    return {
        "cosza_finite": bool(np.isfinite(cza).all()),
        "cosza_max": float(np.nanmax(cza)),
        "cosza_min": float(np.nanmin(cza)),
        "coszda_finite": bool(np.isfinite(czda).all()),
        "coszda_max": float(np.nanmax(czda)),
        "coszda_min": float(np.nanmin(czda)),
        "fdir_finite": bool(np.isfinite(fdir).all()),
        "fdir_max": float(np.nanmax(fdir)),
        "fdir_min": float(np.nanmin(fdir)),
        "latitude_deg": latitude_deg,
        "longitude_deg": longitude_deg,
        "name": name,
        "rows": len(dates),
        "values": [
            {
                "cosza": float(a),
                "coszda": float(d),
                "fdir": float(f),
                "timestamp": str(t),
            }
            for t, a, d, f in zip(dates, cza, czda, fdir)  # noqa: B905 - Python 3.8
        ],
    }


def wind_probe() -> dict[str, object]:
    shape = (1, 1, 1)
    tas = np.full(shape, 308.15)
    humidity = np.full(shape, 50.0)
    pressure = np.full(shape, 101000.0)
    wind = np.full(shape, 5.0)
    solar = np.full(shape, 800.0)
    direct = np.full(shape, 0.7)
    cosine = np.full(shape, 0.8)
    supplied_2m = float(
        np.asarray(
            WBGT.WBGT_Liljegren(
                tas, humidity, pressure, wind, solar, direct, cosine, True
            )
        ).reshape(-1)[0]
    )
    converted_10m = float(
        np.asarray(
            WBGT.WBGT_Liljegren(
                tas, humidity, pressure, wind, solar, direct, cosine, False
            )
        ).reshape(-1)[0]
    )
    return {
        "is2mwind_false_k": converted_10m,
        "is2mwind_true_k": supplied_2m,
        "difference_k": converted_10m - supplied_2m,
    }


def main() -> None:
    output = Path(sys.argv[1])
    source = Path("/opt/upstream-src")
    cases = [
        array_case("one-float64", np.zeros((1,), dtype=np.float64)),
        array_case("vector-float64", np.zeros((100,), dtype=np.float64)),
        array_case("vector-float32", np.zeros((100,), dtype=np.float32)),
        array_case("three-dimensional", np.zeros((100, 1, 1), dtype=np.float64)),
        array_case(
            "non-contiguous",
            np.zeros((200, 1, 1), dtype=np.float64)[::2],
        ),
        array_case("integer", np.zeros((10,), dtype=np.int64)),
    ]
    equinox = np.arange(
        np.datetime64("2025-03-20T00:30:00"),
        np.datetime64("2025-03-21T00:30:00"),
        np.timedelta64(1, "h"),
    )
    selected = np.asarray(
        [
            "2025-03-20T00:30:00",
            "2025-03-20T05:30:00",
            "2025-03-20T06:30:00",
            "2025-03-20T12:30:00",
            "2025-03-20T17:30:00",
            "2025-03-20T18:30:00",
            "2025-03-20T23:30:00",
        ],
        dtype="datetime64[s]",
    )
    solar = [
        solar_case("equator-transitions", selected, 0.0, 0.0),
        solar_case("equator-24h", equinox, 0.0, 0.0),
        solar_case("mid-latitude-24h", equinox, 40.0, 0.0),
        solar_case("high-latitude-equinox-24h", equinox, 70.0, 0.0),
        solar_case("high-latitude-summer", equinox + np.timedelta64(93, "D"), 70.0, 0.0),
        solar_case("high-latitude-winter", equinox + np.timedelta64(276, "D"), 70.0, 0.0),
    ]
    timestamp_dates = np.asarray(
        ["2025-03-20T12:00:00", "2025-03-20T12:30:00", "2025-03-20T13:00:00"],
        dtype="datetime64[s]",
    )
    timestamp_case = solar_case("sub-hour-truncation", timestamp_dates, 0.0, 0.0)
    packages = {}
    for name in (
        "numpy",
        "scipy",
        "Cython",
        "setuptools",
        "wheel",
        "xarray",
        "cftime",
        "pandas",
        "packaging",
        "python-dateutil",
        "pytz",
        "six",
        "tzdata",
    ):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    shared_objects = sorted(source.glob("*.so"))
    ldd = {
        path.name: subprocess.run(
            ["ldd", str(path)], check=True, capture_output=True, text=True
        ).stdout.splitlines()
        for path in shared_objects
    }
    result = {
        "api_cases": cases,
        "architecture": platform.machine(),
        "compiler": platform.python_compiler(),
        "environment": {
            name: os.environ.get(name)
            for name in ("LANG", "TZ", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
        },
        "gcc": subprocess.run(
            ["gcc", "--version"], check=True, capture_output=True, text=True
        ).stdout.splitlines()[0],
        "ldd": ldd,
        "packages": packages,
        "platform": platform.platform(),
        "python": sys.version,
        "solar_cases": solar,
        "source_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(source.glob("*.py*"))
            if path.name in {"WBGT.pyx", "coszenith.pyx", "setupWBGT.py", "setupcoszenith.py"}
        },
        "symbols": {
            module: {symbol: callable(globals()[module].__dict__.get(symbol)) for symbol in symbols}
            for module, symbols in SYMBOLS.items()
        },
        "timestamp_case": timestamp_case,
        "wind_probe": wind_probe(),
    }
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="ascii")


if __name__ == "__main__":
    main()

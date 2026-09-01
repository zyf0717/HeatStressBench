"""Diagnose the interaction between upstream polar logic and ``-Ofast``."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import numpy as np
from Cython.Build import cythonize
from setuptools import Distribution, Extension
from setuptools.command.build_ext import build_ext

SOURCE = Path("/opt/upstream-src/coszenith.pyx")
BUILD = Path("/tmp/coszenith-strict")


def calculate(module: object, latitude_deg: float) -> dict[str, object]:
    dates = np.arange(
        np.datetime64("2025-06-21T00:30:00"),
        np.datetime64("2025-06-22T00:30:00"),
        np.timedelta64(1, "h"),
    )
    latitude = np.ascontiguousarray([[math.radians(latitude_deg)]], dtype=np.float64)
    longitude = np.ascontiguousarray([[0.0]], dtype=np.float64)
    values = np.asarray(module.coszda(dates, latitude, longitude, 1.0)).reshape(-1)
    return {
        "finite": bool(np.isfinite(values).all()),
        "latitude_deg": latitude_deg,
        "maximum": float(np.nanmax(values)),
        "minimum": float(np.nanmin(values)),
        "positive_rows": int((values > 0.0).sum()),
        "values": values.tolist(),
    }


def main() -> None:
    import coszenith as upstream

    extension = Extension(
        "coszenith_strict",
        [str(SOURCE)],
        define_macros=[("NPY_NO_DEPRECATED_API", "NPY_1_7_API_VERSION")],
        extra_compile_args=["-fopenmp", "-Ofast", "-fno-finite-math-only"],
        extra_link_args=["-fopenmp"],
        include_dirs=[np.get_include()],
    )
    extensions = cythonize([extension], force=True, annotate=False)
    distribution = Distribution({"ext_modules": extensions})
    command = build_ext(distribution)
    command.build_lib = str(BUILD)
    command.build_temp = str(BUILD / "objects")
    command.force = True
    command.ensure_finalized()
    command.run()
    shared_object = next(BUILD.glob("coszenith_strict*.so"))
    spec = importlib.util.spec_from_file_location("coszenith_strict", shared_object)
    if spec is None or spec.loader is None:
        raise SystemExit("strict coszenith extension spec is unavailable")
    strict = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(strict)
    result = {
        "change": "append -fno-finite-math-only after preserved -Ofast",
        "current": [calculate(upstream, latitude) for latitude in (62.0, 70.0)],
        "strict_nan_branch": [calculate(strict, latitude) for latitude in (62.0, 70.0)],
    }
    Path(sys.argv[1]).write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main()

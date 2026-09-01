"""GCC build wrapper for untouched Kong & Huber PyWBGT Cython sources."""

from __future__ import annotations

from pathlib import Path

import numpy
from Cython.Build import cythonize
from setuptools import Extension, setup

SOURCE = Path("/opt/upstream-src")
COMMON = {
    "extra_compile_args": ["-fopenmp", "-Ofast"],
    "extra_link_args": ["-fopenmp"],
    "define_macros": [("NPY_NO_DEPRECATED_API", "NPY_1_7_API_VERSION")],
}

extensions = [
    Extension("WBGT", [str(SOURCE / "WBGT.pyx")], libraries=["m"], **COMMON),
    Extension("coszenith", [str(SOURCE / "coszenith.pyx")], **COMMON),
]

setup(
    name="kong-huber-pywbgt-qualification",
    ext_modules=cythonize(extensions, annotate=True),
    include_dirs=[numpy.get_include()],
    zip_safe=False,
)

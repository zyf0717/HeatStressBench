"""Compile generated Kong-Huber PyWBGT C sources with GCC OpenMP."""

from pathlib import Path

import numpy
from setuptools import Extension, setup

SOURCE = Path("/build/source")
COMMON = {
    "extra_compile_args": ["-fopenmp", "-Ofast", "-g0"],
    "extra_link_args": ["-fopenmp"],
    "define_macros": [("NPY_NO_DEPRECATED_API", "NPY_1_7_API_VERSION")],
}

extensions = [
    Extension("WBGT", [str(SOURCE / "WBGT.c")], libraries=["m"], **COMMON),
    Extension("coszenith", [str(SOURCE / "coszenith.c")], **COMMON),
]

setup(
    name="kong-huber-pywbgt-hsb-build",
    ext_modules=extensions,
    include_dirs=[numpy.get_include()],
    zip_safe=False,
)

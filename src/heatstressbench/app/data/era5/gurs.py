"""Verified GURS acquisition and memory-bounded ERA5 terrain aggregation."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from packaging.version import Version

from heatstressbench.errors import BundleError, RecordError
from heatstressbench.framework.locking import LockUnavailableError, exclusive_file_lock
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    sha256_bytes,
    sha256_file,
)

URL = "https://zenodo.org/records/11160893/files/GURS_2020.tif?download=1"
SIZE = 760222653
MD5 = "4702fde127b31dd949b9f256b4364b0e"
DEFAULT_PATH = Path(".hsb/cache/gurs/11160893/GURS_2020.tif")
BLOCK_BYTES = 1024 * 1024
MAXIMUM_ATTEMPTS = 3
WARP_MEMORY_MB = 64
AGGREGATION_REVISION = "gurs-2020-era5-mode-v1"


def _valid_download(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size != SIZE:
        return False
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(BLOCK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest() == MD5


def download_gurs(output: Path | None = None) -> Path:
    """Reuse a verified raster or publish a complete, checksum-verified transfer."""

    path = (DEFAULT_PATH if output is None else output).expanduser().absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tif.part")
    try:
        with exclusive_file_lock(path.with_suffix(".tif.lock")):
            if _valid_download(path):
                return path
            try:
                for attempt in range(MAXIMUM_ATTEMPTS):
                    try:
                        request = urllib.request.Request(
                            URL, headers={"User-Agent": "HeatStressBench"}
                        )
                        with urllib.request.urlopen(request, timeout=60) as response:
                            if response.status != 200:
                                raise BundleError(
                                    f"GURS download HTTP status differs: {response.status}"
                                )
                            with temporary.open("wb") as stream:
                                size = 0
                                while block := response.read(BLOCK_BYTES):
                                    size += len(block)
                                    if size > SIZE:
                                        raise BundleError("GURS download exceeds expected size")
                                    stream.write(block)
                        if not _valid_download(temporary):
                            raise BundleError("GURS download size or MD5 checksum differs")
                        temporary.replace(path)
                        return path
                    except (
                        OSError,
                        urllib.error.URLError,
                        http.client.HTTPException,
                        BundleError,
                    ) as error:
                        temporary.unlink(missing_ok=True)
                        if attempt + 1 == MAXIMUM_ATTEMPTS:
                            raise BundleError(f"GURS download failed: {error}") from error
                        time.sleep(2**attempt)
            finally:
                temporary.unlink(missing_ok=True)
    except LockUnavailableError as error:
        raise BundleError(f"GURS download is already in progress: {path}") from error
    raise AssertionError("unreachable")


def require_gdal() -> str:
    try:
        import rasterio
        import rioxarray  # noqa: F401
    except ImportError as error:
        raise BundleError("automatic wind terrain requires the 'era5' extra") from error
    version = rasterio.__gdal_version__
    if Version(version) < Version("3.11"):
        raise BundleError(
            "automatic wind terrain requires Rasterio linked to GDAL >=3.11 for urban ties; "
            "use Python >=3.12 and upgrade rasterio, or select wind_terrain: urban or rural"
        )
    return version


def grid_identity(latitude: object, longitude: object) -> dict[str, object]:
    """Validate the canonical ERA5 axes without importing geospatial dependencies."""

    import numpy as np

    try:
        axes = [np.asarray(axis, dtype=np.float64) for axis in (latitude, longitude)]
    except (TypeError, ValueError) as error:
        raise BundleError(
            "automatic wind terrain requires numeric ERA5 grid coordinates"
        ) from error
    for axis, sign, limit in zip(axes, (-1, 1), (90, 180), strict=True):
        if (
            axis.ndim != 1
            or not axis.size
            or not np.isfinite(axis).all()
            or (np.abs(axis) > limit).any()
            or (
                axis.size > 1
                and (
                    not (np.diff(axis) * sign > 0).all()
                    or not np.allclose(np.diff(axis), axis[1] - axis[0], rtol=0, atol=1e-9)
                )
            )
        ):
            raise BundleError("automatic wind terrain requires a regular canonical ERA5 grid")
    if axes[1][-1] >= 180:
        raise BundleError("automatic wind terrain requires longitudes in [-180, 180)")
    return {
        "grid_sha256": sha256_bytes(
            canonical_json(
                {
                    "latitude": [float(value).hex() for value in axes[0]],
                    "longitude": [float(value).hex() for value in axes[1]],
                }
            )
        ),
        "shape": [len(axis) for axis in axes],
    }


def aggregate_gurs(path: Path, latitude: object, longitude: object) -> object:
    """Apply GDAL mode to a disk-backed band on the exact ERA5 destination grid."""

    require_gdal()
    import numpy as np
    import rasterio
    import rioxarray  # noqa: F401
    import xarray as xr
    from rasterio.enums import Resampling
    from rasterio.transform import from_origin
    from rasterio.warp import reproject

    identity = grid_identity(latitude, longitude)
    lat, lon = np.asarray(latitude), np.asarray(longitude)
    dy = float(lat[0] - lat[1]) if len(lat) > 1 else 0.25
    dx = float(lon[1] - lon[0]) if len(lon) > 1 else 0.25
    transform = from_origin(float(lon[0]) - dx / 2, float(lat[0]) + dy / 2, dx, dy)
    template = (
        xr.DataArray(
            np.full(identity["shape"], 127, dtype=np.uint8),
            dims=("y", "x"),
            coords={"y": lat, "x": lon},
        )
        .rio.write_crs("EPSG:4326")
        .rio.write_transform(transform)
    )
    try:
        with rasterio.open(path) as source:
            if (
                source.count != 1
                or source.crs is None
                or source.nodata != 127
                or source.dtypes != ("uint8",)
            ):
                raise BundleError("GURS raster band, CRS, dtype, or nodata differs")
            reproject(
                source=rasterio.band(source, 1),
                destination=template.data,
                dst_transform=template.rio.transform(recalc=False),
                dst_crs=template.rio.crs,
                src_nodata=127,
                dst_nodata=127,
                resampling=Resampling.mode,
                warp_mem_limit=WARP_MEMORY_MB,
                num_threads=1,
                MODE_TIES="MIN",
            )
    except (OSError, ValueError, rasterio.errors.RasterioError) as error:
        raise BundleError(f"GURS raster aggregation failed: {error}") from error
    if not np.isin(template.data, (1, 2, 127)).all():
        raise BundleError("GURS raster settlement classes differ")
    return np.asarray(template.data == 1, dtype=np.bool_)


@dataclass(frozen=True, slots=True)
class TerrainGrid:
    path: Path
    metadata: dict[str, object]

    def load(self, latitude: object, longitude: object) -> object:
        import numpy as np

        try:
            if self.path.is_symlink():
                raise BundleError("wind terrain mask must be a regular owned file")
            if any(
                self.metadata.get(key) != value
                for key, value in grid_identity(latitude, longitude).items()
            ) or self.metadata.get("sha256") != sha256_file(self.path):
                raise BundleError("wind terrain mask identity differs")
            values = np.load(self.path, allow_pickle=False)
            if values.dtype != np.bool_ or list(values.shape) != self.metadata["shape"]:
                raise BundleError("wind terrain mask shape or dtype differs")
            values.flags.writeable = False
            return values
        except (OSError, ValueError, KeyError) as error:
            raise BundleError(f"wind terrain mask is unavailable: {self.path}") from error


def prepare_terrain_grid(latitude: object, longitude: object) -> TerrainGrid:
    version = require_gdal()
    grid = grid_identity(latitude, longitude)
    source = download_gurs()
    metadata = {
        **grid,
        "source": {"url": URL, "md5": MD5, "size": SIZE, "sha256": sha256_file(source)},
        "aggregation_revision": AGGREGATION_REVISION,
        "gdal_version": version,
        "resampling": "mode",
        "tie_break": "urban",
        "empty_cell": "rural",
    }
    key = sha256_bytes(canonical_json(metadata))
    path = source.parent / f"{key}.npy"
    descriptor = path.with_suffix(".json")
    try:
        with exclusive_file_lock(path.with_suffix(".lock")):
            if descriptor.is_file():
                try:
                    recorded = read_object(descriptor)
                    artifact = TerrainGrid(path, recorded)
                    if {k: v for k, v in recorded.items() if k != "sha256"} == metadata:
                        artifact.load(latitude, longitude)
                        return artifact
                except (BundleError, RecordError):
                    pass
            values = aggregate_gurs(source, latitude, longitude)
            import numpy as np

            stream = io.BytesIO()
            np.save(stream, values, allow_pickle=False)
            content = stream.getvalue()
            metadata["sha256"] = sha256_bytes(content)
            atomic_write(path, content)
            atomic_write(descriptor, canonical_json(metadata))
            return TerrainGrid(path, metadata)
    except LockUnavailableError as error:
        raise BundleError("GURS grid aggregation is already in progress") from error


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download and verify the GURS 2020 settlement raster"
    )
    parser.add_argument("output", nargs="?", type=Path)
    arguments = parser.parse_args()
    try:
        print(download_gurs(arguments.output))
    except (BundleError, OSError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()

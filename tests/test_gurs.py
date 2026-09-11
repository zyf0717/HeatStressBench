from __future__ import annotations

import hashlib
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
from packaging.version import Version

from heatstressbench.app.data.era5 import gurs
from heatstressbench.errors import BundleError
from heatstressbench.framework.locking import exclusive_file_lock
from heatstressbench.framework.records import canonical_json, sha256_bytes


@pytest.fixture
def http_source(monkeypatch):
    content = b"test-raster" * 1000
    state = {"body": content, "status": 200, "requests": 0, "truncate": False}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"] += 1
            self.send_response(state["status"])
            self.send_header("Content-Length", str(len(state["body"])))
            self.end_headers()
            self.wfile.write(state["body"][:3] if state["truncate"] else state["body"])
            self.close_connection = True

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(gurs, "URL", f"http://127.0.0.1:{server.server_port}/GURS_2020.tif")
    monkeypatch.setattr(gurs, "SIZE", len(content))
    monkeypatch.setattr(gurs, "MD5", hashlib.md5(content, usedforsecurity=False).hexdigest())
    monkeypatch.setattr(gurs, "BLOCK_BYTES", 512)
    monkeypatch.setattr(gurs.time, "sleep", lambda _seconds: None)
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_download_streams_and_reuses_verified_cache(tmp_path, http_source, monkeypatch):
    path = tmp_path / "cache/GURS_2020.tif"
    monkeypatch.setattr(gurs, "DEFAULT_PATH", path)
    assert gurs.download_gurs() == path
    assert path.read_bytes() == http_source["body"]
    assert gurs.download_gurs(path) == path
    assert http_source["requests"] == 1
    assert not path.with_suffix(".tif.part").exists()


@pytest.mark.parametrize("failure", ["http", "checksum", "truncated", "oversize"])
def test_download_failure_is_bounded_and_atomic(tmp_path, http_source, failure):
    path = tmp_path / "GURS_2020.tif"
    path.write_bytes(b"previous file")
    if failure == "http":
        http_source["status"] = 503
    elif failure == "checksum":
        http_source["body"] = b"x" * gurs.SIZE
    elif failure == "truncated":
        http_source["truncate"] = True
    else:
        http_source["body"] += b"extra"
    with pytest.raises(BundleError, match="GURS download failed"):
        gurs.download_gurs(path)
    assert http_source["requests"] == gurs.MAXIMUM_ATTEMPTS
    assert path.read_bytes() == b"previous file"
    assert not path.with_suffix(".tif.part").exists()


def test_corrupt_cached_raster_is_replaced(tmp_path, http_source):
    path = tmp_path / "GURS_2020.tif"
    path.write_bytes(b"x" * gurs.SIZE)
    gurs.download_gurs(path)
    assert path.read_bytes() == http_source["body"]


def test_downloader_lock_contention_does_not_touch_transfer(tmp_path, http_source):
    path = tmp_path / "GURS_2020.tif"
    part = path.with_suffix(".tif.part")
    part.write_bytes(b"other writer")
    with (
        exclusive_file_lock(path.with_suffix(".tif.lock")),
        pytest.raises(BundleError, match="already in progress"),
    ):
        gurs.download_gurs(path)
    assert http_source["requests"] == 0
    assert part.read_bytes() == b"other writer"


def test_keyboard_interrupt_cleans_partial_download(tmp_path, http_source, monkeypatch):
    path = tmp_path / "GURS_2020.tif"

    class Interrupted(io.BytesIO):
        status = 200

        def read(self, size=-1):
            assert size == gurs.BLOCK_BYTES
            if self.tell():
                raise KeyboardInterrupt
            return super().read(size)

    monkeypatch.setattr(gurs.urllib.request, "urlopen", lambda *a, **kw: Interrupted(b"x" * 4096))
    with pytest.raises(KeyboardInterrupt):
        gurs.download_gurs(path)
    assert not path.exists()
    assert not path.with_suffix(".tif.part").exists()


def test_downloader_cli(tmp_path, http_source, monkeypatch, capsys):
    path = tmp_path / "gurs.tif"
    monkeypatch.setattr(gurs.sys, "argv", ["hsb-gurs-download", str(path)])
    gurs.main()
    assert capsys.readouterr().out.strip() == str(path)


@pytest.fixture
def raster_tools():
    rasterio = pytest.importorskip("rasterio")
    pytest.importorskip("rioxarray")
    if Version(rasterio.__gdal_version__) < Version("3.11"):
        pytest.skip("urban mode ties require GDAL >=3.11")
    return rasterio


@pytest.fixture
def raster(tmp_path, raster_tools):
    values = np.full((8, 8), 127, dtype=np.uint8)
    values[:4, :4] = 1
    values[0, 0] = 2
    values[:4, 4:] = 2
    values[0, 4] = 1
    values[4:6, :4] = 2
    values[6:, :4] = 1  # tie; urban wins despite rural appearing first
    path = tmp_path / "GURS_2020.tif"
    with raster_tools.open(
        path,
        "w",
        driver="GTiff",
        count=1,
        dtype="uint8",
        height=8,
        width=8,
        transform=raster_tools.transform.from_origin(9.875, 0.375, 0.0625, 0.0625),
        crs="EPSG:4326",
        nodata=127,
    ) as dataset:
        dataset.write(values, 1)
    return path


def test_settlement_mode_ties_and_empty_cells(raster):
    actual = gurs.aggregate_gurs(raster, (0.25, 0.0), (10.0, 10.25))
    assert actual.dtype == np.bool_
    np.testing.assert_array_equal(actual, [[True, False], [True, False]])


def test_background_does_not_outvote_settlements(raster, raster_tools):
    with raster_tools.open(raster, "r+") as dataset:
        values = np.full((8, 8), 127, dtype=np.uint8)
        values[0, 0] = 1
        values[0, 4] = 2
        dataset.write(values, 1)
    np.testing.assert_array_equal(
        gurs.aggregate_gurs(raster, (0.25, 0), (10, 10.25)),
        [[True, False], [False, False]],
    )


def test_aggregation_uses_disk_band_and_bounded_mode(raster, monkeypatch):
    from rasterio import Band, warp
    from rasterio.enums import Resampling

    original = warp.reproject
    calls = []

    def reproject(**kwargs):
        assert isinstance(kwargs["source"], Band)
        assert kwargs["resampling"] == Resampling.mode
        assert kwargs["MODE_TIES"] == "MIN"
        assert kwargs["warp_mem_limit"] == 64
        assert kwargs["num_threads"] == 1
        assert kwargs["src_nodata"] == kwargs["dst_nodata"] == 127
        calls.append(kwargs["destination"].shape)
        return original(**kwargs)

    monkeypatch.setattr(warp, "reproject", reproject)
    gurs.aggregate_gurs(raster, (0.25, 0.0), (10.0, 10.25))
    assert calls == [(2, 2)]


@pytest.mark.parametrize("mollweide", [False, True])
def test_mode_matches_rioxarray_reference(raster, tmp_path, raster_tools, mollweide):
    import rioxarray
    import xarray as xr
    from rasterio.enums import Resampling

    if mollweide:
        projected = tmp_path / "mollweide.tif"
        with rioxarray.open_rasterio(raster) as data:
            data.rio.reproject("ESRI:54009", resampling=Resampling.nearest).rio.to_raster(projected)
        raster = projected
    template = xr.DataArray(
        np.zeros((2, 2)), dims=("y", "x"), coords={"y": [0.25, 0.0], "x": [10, 10.25]}
    ).rio.write_crs("EPSG:4326")
    with rioxarray.open_rasterio(raster, masked=True) as data:
        reference = data.squeeze("band", drop=True).rio.reproject_match(
            template, resampling=Resampling.mode, MODE_TIES="MIN"
        )
    actual = gurs.aggregate_gurs(raster, (0.25, 0.0), (10.0, 10.25))
    np.testing.assert_array_equal(actual, reference.values == 1)


@pytest.mark.parametrize("lat,lon", [(90.0, -180.0), (-90.0, 179.75), (0.25, 10.0)])
def test_singletons_and_uncovered_polar_dateline_cells(raster, lat, lon):
    result = gurs.aggregate_gurs(raster, (lat,), (lon,))
    assert result.shape == (1, 1)
    assert bool(result[0, 0]) == (lon == 10.0)


@pytest.mark.parametrize(
    "lat,lon",
    [
        ((), (0,)),
        ((0,), ()),
        ((0, 0.25), (0,)),
        ((0.5, 0.25, -0.25), (0,)),
        ((0,), (0, 0)),
        ((0,), (0, 0.25, 1)),
        ((float("nan"),), (0,)),
        ((91,), (0,)),
        ((0,), (180,)),
        ((0,), (359.75,)),
    ],
)
def test_invalid_grid_is_rejected(lat, lon):
    with pytest.raises(BundleError, match=r"grid|longitudes"):
        gurs.grid_identity(lat, lon)


@pytest.mark.parametrize("broken", ["crs", "nodata", "classes", "band", "dtype", "file"])
def test_malformed_raster_fails(raster, raster_tools, broken):
    if broken == "file":
        raster.write_bytes(b"not a TIFF")
    else:
        with raster_tools.open(raster) as source:
            profile = source.profile
            values = source.read(1)
        if broken == "classes":
            values[:] = 9
        elif broken == "band":
            profile["count"] = 2
        elif broken == "dtype":
            profile["dtype"] = "uint16"
        else:
            profile[broken] = None
        with raster_tools.open(raster, "w", **profile) as destination:
            destination.write(values, 1)
    with pytest.raises(BundleError, match="GURS raster"):
        gurs.aggregate_gurs(raster, (0.25, 0), (10, 10.25))


def test_older_gdal_fails_before_download(monkeypatch):
    rasterio = pytest.importorskip("rasterio")
    pytest.importorskip("rioxarray")
    monkeypatch.setattr(rasterio, "__gdal_version__", "3.10.3")
    with pytest.raises(BundleError, match=r"GDAL >=3\.11"):
        gurs.prepare_terrain_grid((0,), (0,))


def test_grid_cache_reuse_corruption_and_invalidation(raster, monkeypatch):
    monkeypatch.setattr(gurs, "download_gurs", lambda: raster)
    original = gurs.aggregate_gurs
    calls = []

    def aggregate(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(gurs, "aggregate_gurs", aggregate)
    first = gurs.prepare_terrain_grid((0.25, 0), (10, 10.25))
    assert gurs.prepare_terrain_grid((0.25, 0), (10, 10.25)) == first
    assert len(calls) == 1
    assert not first.load((0.25, 0), (10, 10.25)).flags.writeable
    first.path.write_bytes(b"corrupt")
    assert gurs.prepare_terrain_grid((0.25, 0), (10, 10.25)) == first
    assert len(calls) == 2
    changed = gurs.prepare_terrain_grid((0.25, 0), (10.25, 10.5))
    assert changed.path != first.path
    monkeypatch.setattr(gurs, "AGGREGATION_REVISION", "next-revision")
    assert gurs.prepare_terrain_grid((0.25, 0), (10, 10.25)).path != first.path
    assert len(calls) == 4


def test_mask_rejects_wrong_shape_dtype_and_coordinates(tmp_path):
    path = tmp_path / "mask.npy"
    for values in [np.zeros((2, 1), dtype=bool), np.zeros((1, 1), dtype=np.uint8)]:
        buffer = io.BytesIO()
        np.save(buffer, values, allow_pickle=False)
        path.write_bytes(buffer.getvalue())
        artifact = gurs.TerrainGrid(
            path,
            {
                **gurs.grid_identity((0,), (0,)),
                "sha256": sha256_bytes(buffer.getvalue()),
            },
        )
        with pytest.raises(BundleError, match="shape or dtype"):
            artifact.load((0,), (0,))
        with pytest.raises(BundleError, match="identity"):
            artifact.load((0.25,), (0,))


def test_grid_cache_descriptor_is_atomic_commit(raster, monkeypatch):
    monkeypatch.setattr(gurs, "download_gurs", lambda: raster)
    artifact = gurs.prepare_terrain_grid((0.25, 0), (10, 10.25))
    artifact.path.with_suffix(".json").write_bytes(canonical_json({"incomplete": True}))
    rebuilt = gurs.prepare_terrain_grid((0.25, 0), (10, 10.25))
    assert rebuilt == artifact


def test_grid_cache_binds_source_and_gdal_and_locks_writers(raster, monkeypatch):
    monkeypatch.setattr(gurs, "download_gurs", lambda: raster)
    first = gurs.prepare_terrain_grid((0.25, 0), (10, 10.25))
    with (
        exclusive_file_lock(first.path.with_suffix(".lock")),
        pytest.raises(BundleError, match="aggregation is already in progress"),
    ):
        gurs.prepare_terrain_grid((0.25, 0), (10, 10.25))
    with raster.open("ab") as stream:
        stream.write(b"changed source identity")
    changed_source = gurs.prepare_terrain_grid((0.25, 0), (10, 10.25))
    assert first.path != changed_source.path
    monkeypatch.setattr(gurs, "require_gdal", lambda: "3.99.0")
    assert gurs.prepare_terrain_grid((0.25, 0), (10, 10.25)).path != changed_source.path

# Data

## Providers and presets

Providers describe source kinds: `generated`, `csv`, `nasa-power`, `era5`, and
the deferred `netcdf` interface. Packaged presets are `generator-n`,
`decomposition-sweep`, `nasa-power`, and `era5-global`; the remote presets do not
embed a year. Use `hsb datasets` to list all presets. In a source checkout, prefix
`hsb` commands with `uv run`, as in the [setup instructions](../README.md#setup-from-a-clone).

Target containers consume projected workloads, never provider acquisitions or
arbitrary user CSV directly:

```mermaid
flowchart TD
    generated["generator-n or decomposition-sweep"] --> provider["Provider build and schema validation"]
    csv["Local CSV plus optional mapping"] --> provider
    nasa["NASA POWER monthly responses"] --> normalize["Normalize and bundle"]
    era5["ERA5 yearly acquisition plans and NetCDF artifacts"] --> descriptor["Verify content-addressed descriptor"]
    normalize --> provider
    descriptor --> provider

    provider --> semantics["Provider-specific decode, normalization, and domain validation"]
    semantics --> accepted["Verified executable rows"]
    semantics --> rejected["Explicit evidence for rejected rows, when present"]
    accepted --> selection["Apply configured date selection"]
    selection --> shards["Create deterministic bounded shards"]

    shards --> materializer["Host-side target API projection"]
    targetConfig["Target capabilities, wind height, and terrain"] --> materializer
    wind["Canonical 10 m wind or native NASA POWER WS2M and WS10M"] --> materializer
    materializer --> workloads["Per-target workload CSVs"]
    materializer --> maps["Row maps, digests, and rejection counts"]
    workloads --> containers["Recorded target images"]
    containers --> results["Validated CSV or Parquet results"]
    maps --> verification["Projection and result verification evidence"]
    results --> verification
```

These are semantic stages, not one common intermediate format. Bundled providers
normalize during bundle construction; global ERA5 is decoded lazily by bounded
execution shard.

ERA5 acquisition requires the `era5` extra and CDS credentials. The clone setup
installs all extras; for a minimal checkout environment, use:

```sh
uv sync --locked --extra era5 --extra analysis
uv run hsb doctor .hsb/configs/run.yaml
```

An existing ERA5 acquisition or current NASA POWER acquisition or bundle can be
reused without credentials. NASA POWER inputs created before the dual-height
contract must be downloaded again to a new path because they lack `WS2M`.

Both remote providers acquire inclusive month ranges using only `--from YYYY-MM`
and `--to YYYY-MM`:

```sh
hsb data acquire nasa-power OUTPUT --from 2024-12 --to 2025-01
hsb data acquire era5-global OUTPUT --from 2024-12 --to 2025-01
```

These acquisition-command values are calendar months. By contrast, `hsb init`
and run YAML use inclusive daily `YYYY-MM-DD` ranges. See the
[initialization matrix and examples](configuration.md#initialization).

NASA POWER hourly UTC coverage begins at `2001-01`. ERA5 coverage begins at
`1940-01`. No upper year is compiled into HeatStressBench; upstream availability
is authoritative. NASA POWER requests are checkpointed by month in an adjacent
`.OUTPUT.partial` directory; rerunning the identical command resumes verified
responses. Cross-year ERA5 ranges are partitioned into resumable yearly plans.

Point the preset at its directory (or a file inside it) and optionally select an
inclusive daily execution window:

```yaml
dataset:
  preset: nasa-power
  path: .hsb/acquired/nasa-power/2001-01_to_2025-12
  date_from: 2025-01-01
  date_to: 2025-12-31
```

Relative paths are resolved from the YAML file.

NASA POWER normalization uses the
`hsb-wbgt-nasa-power-hourly-sharded-v2` dataset contract and retains both native
`WS2M` and `WS10M`. Rows are ordered by
year, declared location, month, and hour. Comparison runs execute one bounded
calendar-year shard and write one result per target at
`results/YYYY/0001/TARGET/results.parquet`. Install the required writer with
`uv sync --extra parquet`. Performance runs concatenate the same annual
projections into their existing combined CSV workload.

Projected workload names and cohort identities use the exact semantic profiles
`base`, `heatstress`, `julia`, and `kwodzicki-pywbgt`. The `heatstress` projection retains
the target-native fixed controls: pressure 1010 hPa, direct fraction 0.8,
interval-start timestamps, configured wind-height conversion, and established
rounding and row order. These names select input semantics; they do not alter the
target-native WBGT, Tnwb, or Tg calculations.

Generated, copied local CSV, and NASA POWER executable datasets are bundled into
the run. Global ERA5 uses a lightweight descriptor whose source is
identified by the request and ordered artifact SHA-256 digests; absolute source
paths are never part of the descriptor.

Automatic global ERA5 acquisitions are retained under
`.hsb/acquired/era5-global/FROM_to_TO`. After moving an acquisition, pass
`--dataset-source PATH` to `hsb run RUN/run-manifest.json` or `hsb resume RUN`.
The supplied acquisition is fully verified against the recorded content ID;
its storage path is not part of that identity.
Standalone descriptor verification likewise requires
`hsb data verify era5-global DESCRIPTOR --source ACQUISITION`.

## Automatic ERA5 wind terrain

For Argonne C, heatmetrics, HeatStress.jl, Kwodzicki pywbgt, lwbgt, and mdljts/wbgt,
`wind_terrain: auto` (the default) derives one boolean per ERA5 cell from
[GURS_2020.tif](https://zenodo.org/records/11160893). Class 1 is urban, class 2
is rural, and declared nodata 127 is excluded. Rasterio's `Resampling.mode`
aggregates the contributing settlement pixels onto the exact ERA5 coordinate
grid. `MODE_TIES=MIN` selects urban on ties; cells without settlement data are
rural. This is settlement-only mode, with GDAL's standard approximate source
footprints during reprojection, rather than an urban fraction of total land area.
The 2020 classification applies to all ERA5 dates in the run.

The first auto run streams the approximately 760 MB raster into
`.hsb/cache/gurs/11160893/GURS_2020.tif`, checking its size and published MD5 before
atomic publication. Download it separately with:

```sh
uv run --extra era5 hsb-gurs-download
uv run --extra era5 hsb-gurs-download /data/GURS_2020.tif
```

The optional output path is for standalone acquisition; automatic runs use the
default cache location. Corrupt cache entries are rebuilt, transfers retry at
most three times, and concurrent writers fail with a lock-contention message.

Aggregation reads a disk-backed raster band with a 64 MB warp-memory limit;
the full-resolution raster is never loaded into a Python array. The coarse mask
is cached by raster checksum, exact grid, aggregation revision, and GDAL version.
Each run also stores `terrain/urban.npy` and binds its checksum and source
metadata into the target configurations. Verification, resume, and exact reruns
use the run-owned mask without downloading or reaggregating GURS.

Install the `era5` extra. Auto aggregation requires GDAL >=3.11 for its tie
policy; standard current Rasterio wheels meet this on Python >=3.12. Older GDAL
installations can use explicit `urban` or `rural`, which bypass the raster.
Non-ERA5 runs require an explicit terrain selection for these four targets.

## Canonical WBGT CSV

Without a mapping file, CSV requires exactly these headers:

```text
row_id
air_temperature_c
dew_point_c
wind_speed_m_s
solar_radiation_w_m2
timestamp_utc
longitude_deg_east
latitude_deg_north
pressure_hpa
direct_fraction
```

Header order may differ. Missing, duplicate, and unknown headers fail. Structural
row corruption fails. Scientific/domain-invalid rows are explicitly written to
`dataset/rejections.csv`; values are never silently coerced. A dataset with no
executable rows fails before target preparation.

An optional JSON mapping may bind source columns or supported constants and
declare supported source units. Every canonical field must be bound exactly once.
Ignored source columns are recorded. There is no fuzzy column inference.

Local source CSV and mapping bytes are copied into the run bundle and digested.
The canonical `wind_speed_m_s` field is defined at 10 m. HeatStress,
HeatStressR, and meteor may select a 2 m host-side projection in YAML; other
targets always receive the canonical 10 m value.

## NetCDF

Schema version 1 defines the future provider contract and canonical variable and
dimension expectations. Selecting `provider: netcdf` currently fails validation
with an explicit unsupported diagnostic; there is no partial interpretation.

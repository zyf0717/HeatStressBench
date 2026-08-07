# Data profiles

Data commands separate remote acquisition from normalization. Acquisition
stores source responses without treating them as validated input. Build creates
a normalized, digest-addressed bundle. Verify re-reads content and checks the
profile-specific scientific and structural invariants.

## Packaged profiles

| ID | Classification | Purpose | Remote acquisition |
|---|---|---|---|
| `decomposition-sweep` | generated | Target-aware anchored factor decomposition | No |
| `generator-n` | generated | Exact deterministic coverage workload | No |
| `local-csv` | declared by mapping | Import user-supplied tabular inputs | No |
| `nasa-power-2025` | model-derived | Fixed 2025 hourly point sampling profile | Yes, NASA POWER API |
| `era5-land-2025-pilot` | model-derived | Fixed December 2025 gridded pilot | Yes, Copernicus CDS |
| `era5-global-2025` | model-derived | Full-year global ERA5 acquisition descriptor and sharded campaigns | Yes, Copernicus CDS |

List profiles with `uv run hsb catalog list profiles`. A packaged ID may be
replaced by a `path:<profile.json>` reference. Its explicit `handler` must name
one of the six implemented data handlers.

## Canonical WBGT inputs

The generated and imported workloads use one row per evaluation with:

```text
row_id, air_temperature_c, dew_point_c, wind_speed_m_s,
solar_radiation_w_m2, timestamp_utc, longitude_deg_east,
latitude_deg_north, pressure_hpa, direct_fraction
```

Rows require unique ASCII IDs, whole-second UTC timestamps, finite decimals,
dew point not above air temperature, non-negative wind/radiation, valid
coordinates, positive pressure, and direct fraction in `[0, 1]`. Direct
fraction must be zero when radiation is zero. Provider-specific realistic
bundles retain additional source and harmonization fields.

## Generator N

Generator N creates 4,096 rows by default using SplitMix64 and integer-only
midpoint-stratified sampling. The fixed seed is `0x4853425f57424754`.
It contains 3,072 daylight and 1,024 night rows across March and September
2024 reference dates. It spans temperature, dew-point depression, wind,
longitude, tropical latitude, pressure, radiation, and direct fraction without
depending on network data or binary floating-point generation. Recipe
`generator-n-v2` rounds each longitude-adjusted UTC instant to its nearest exact
hour so the generated workload directly satisfies the fixed `utc-hour` target
configuration.

For throughput workloads, `--rows` selects a custom size. Recipe
`generator-n-v3` independently seeds and samples each row, streams bundle
generation in constant memory, and remains exactly reproducible. It preserves
the same ranges, 75/25 daylight-night sampling, reference dates, and validity
constraints without repeating a smaller workload.

```sh
uv run hsb data build generator-n .hsb/data/generator-n
uv run hsb data verify generator-n .hsb/data/generator-n

# Approximately one million unique sampled rows
uv run hsb data build generator-n .hsb/data/generator-n-1m --rows 1000000
```

The bundle contains `workload.csv`, `row-digests.csv`, and `manifest.json`.
Verification regenerates the expected bytes and requires exact equality.

## Decomposition sweep

`decomposition-sweep-v2` generates 8,234 design cases mapped onto 8,217 unique
canonical rows. Five declared reference scenarios retain every valid one-factor
level, but two-factor cases are limited to 15 declared Tg/Tnwb mechanism pairs.
Separate boundary cases cover wind floors, direct-fraction clamping, legacy
radiation/zenith thresholds, solar and calendar seams, and wet-bulb pressure-pole
stress. Every case declares `outcome_scope` and `mechanism`; these are
anchor-conditional engineering probes rather than climate-frequency claims.
Analysis assigns deduplicated rows to the exclusive `reference`,
`implementation-boundary`, `physical-stress`, or `solver-pathology` tier. The
combined `all-designed-cases` result is labelled an engineering-design aggregate.

```sh
uv run hsb data build decomposition-sweep .hsb/data/decomposition-sweep
uv run hsb data verify decomposition-sweep .hsb/data/decomposition-sweep
```

The bundle includes the workload, a many-to-many design-case map, the complete
factor/anchor/policy definition, row digests, and a manifest. Pressure and
direct fraction vary in the source. Campaign projection preserves them for
targets with row-varying controls and applies each other target's declared
fixed or internally derived policy.

New builds use schema `hsb-wbgt-decomposition-sweep-v2`. Verification dispatches
by manifest identity and retains exact read/verification support for historical
`decomposition-sweep-v1` bundles without changing their meaning or hashes.

## Local CSV

The local importer requires a UTF-8 source CSV and a JSON mapping manifest:

```sh
uv run hsb data build local-csv .hsb/data/imported \
  --source observations.csv \
  --mapping mapping.json
uv run hsb data verify local-csv .hsb/data/imported
```

The mapping must bind every canonical field exactly once through either
`columns` or `constants`, identify the source classification and rights
reference, declare canonical units, use UTC whole-second timestamps, and name a
transformation. Invalid scientific rows are written to `rejections.csv`; empty
imports and duplicate row IDs fail the build. The resulting generic bundle
contains data, provenance, transformation, optional rejection, and manifest
artifacts.

## NASA POWER 2025

The fixed sampling profile requests seven parameters for 12 locations and four
14-day seasonal windows, for 48 requests and 16,128 expected hourly rows before
rejection. It retains source and derived relative humidity, 10 m wind,
pressure, global and diffuse irradiance, normalized radiation partition, and
location/window identities.

```sh
uv run hsb data acquire nasa-power-2025 .hsb/acquired/nasa-power-2025
uv run hsb data build nasa-power-2025 .hsb/data/nasa-power-2025 \
  --source .hsb/acquired/nasa-power-2025
uv run hsb data verify nasa-power-2025 .hsb/data/nasa-power-2025
```

Build verifies request identity, response structure and source lineage, raw
digests, units, temporal coverage, and normalization rules. The observed API
version is recorded as metadata but is not an acceptance constraint.
`--source-notes` is optional and, when supplied, is retained as source context.
The manifest declares `workload.csv` under its `workload` artifact as the
executable source for target projection.

## ERA5 Land pilot

The pilot requests ERA5 single-level data on a 0.25° grid for 15–21 December
2025 in three regions: Singapore/coastal, New Delhi/inland, and
Yakutsk/high-latitude. Nine deterministic NetCDF requests cover instantaneous,
accumulated-radiation, and invariant land-mask variable groups.

Install optional dependencies and configure Copernicus credentials before
acquisition:

```sh
uv sync --locked --extra era5
uv run hsb data acquire era5-land-2025-pilot .hsb/acquired/era5-pilot
uv run hsb data build era5-land-2025-pilot .hsb/data/era5-pilot \
  --source .hsb/acquired/era5-pilot
uv run hsb data verify era5-land-2025-pilot .hsb/data/era5-pilot
```

Land cells are selected directly from ERA5's `land_sea_mask > 0.5`. Build records
grid selection, row digests, transformation metadata, source context, and explicit
rejection reasons. Upstream dataset and retrieval-client release versions are
informational and are not pinned by validation.
The manifest declares `data.csv` with artifact role `data` as the executable
source for target projection.

### Global ERA5 acquisition

The optional `hsb-era5-download` utility acquires one full global year of the
ERA5 single-level fields required by the WBGT workflow. It writes one static
land-mask response plus monthly instantaneous and accumulated-radiation NetCDF
responses. Remote job IDs, request identities, checksums, validation metadata,
and progress are checkpointed so rerunning the same command resumes safely.

```sh
uv run --extra era5 hsb-era5-download 2025 \
  /shared/datasets/era5-single-levels/2025-global-0.25
```

The utility submits at most five asynchronous CDS jobs by default; use
`--max-active-jobs` to select a value from 1 through 10. The raw responses cover
the complete 0.25° grid. Land-only selection remains a later local operation.

### Global ERA5 campaign dataset

Build the campaign-ready logical dataset without copying or rewriting NetCDF:

```sh
uv run --extra era5 hsb data build era5-global-2025 \
  .hsb/data/era5-global-2025 \
  --source .hsb/acquired/era5-global-2025
uv run --extra era5 hsb data verify era5-global-2025 \
  .hsb/data/era5-global-2025
```

Schema `hsb-wbgt-era5-global-hourly-monthly-v1` contains only a canonical,
content-addressed manifest referencing the completed acquisition. Its adapter
plans logical UTC days and reads the required 24-hour slices from the monthly
instantaneous and accumulated files. Reads use each variable's actual NetCDF
latitude chunk alignment, retain native source-longitude order until land-cell
selection, and convert only selected values to `float64`. Bounded NumPy
transformations preserve cell-major/hour-major ordering, row identities,
rejection precedence, and half-even formatting. Projection batches contain at
most 2,048 cells; exact strings are assembled into shared Arrow arrays and
written to four transient, container-ready CSVs per shard. Three targets share
the same modern-schema file. No canonical CSV or Parquet shard is written. The
descriptor records the absolute acquisition path and must be rebuilt if that
source moves; rebuilding does not rewrite source data.

CDS monthly responses may encode longitude as ascending `[0, 360)`. The adapter
maps values at or above 180° by subtracting 360°, then applies the resulting
stable column permutation to the land mask and every instantaneous and
accumulated slice. Downstream longitude is therefore strictly ascending
`[-180, 180)`, and land selection, shard order, grid-cell IDs, and row IDs all
use that canonical coordinate order. The source NetCDF files are not rewritten.

The earlier schema `hsb-wbgt-era5-global-hourly-sharded-v1` remains supported
for physically prepared daily files. Its manifest declares a two-dimensional
land mask and an ordered list of daily NetCDF artifacts containing all seven
required variables. Daily-file inputs must already use the canonical ascending
`[-180, 180)` longitude order.

## Campaign input

`hsb campaign start` identifies each supported bundle format from
`manifest.json` and re-runs the corresponding verifier. Non-sharded bundles
resolve executable artifacts from declarations rather than filename guesses;
malformed, duplicate, absolute, traversing, symlinked, or missing artifact
paths are rejected before a campaign directory is created. The monthly global
ERA5 descriptor instead pins its intentionally external acquisition by absolute
path and content identity.

Generator N's declared `workload.csv` and local CSV's role-`data` artifact use
the canonical generated projection. NASA POWER's `workload` declaration and
ERA5's single role-`data` declaration select their realistic projections.
Both global ERA5 manifests select the multi-shard adapter and Parquet store.

All acquisition and build outputs are exclusive: commands fail if the output
path already exists, preventing accidental overwrite of source or normalized
artifacts.

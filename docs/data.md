# Data profiles

Data commands separate remote acquisition from normalization. Acquisition
stores source responses without treating them as validated input. Build creates
a normalized, digest-addressed bundle. Verify re-reads content and checks the
profile-specific scientific and structural invariants.

## Packaged profiles

| ID | Classification | Purpose | Remote acquisition |
|---|---|---|---|
| `generator-n` | generated | Exact deterministic coverage workload | No |
| `local-csv` | declared by mapping | Import user-supplied tabular inputs | No |
| `nasa-power-2025` | model-derived | Fixed 2025 hourly point sampling profile | Yes, NASA POWER API |
| `era5-land-2025-pilot` | model-derived | Fixed December 2025 gridded pilot | Yes, Copernicus CDS |

List profiles with `uv run hsb data list`. A packaged ID may be replaced by a
`path:<profile.json>` reference, but provider dispatch remains restricted to the
four implemented providers.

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

Generator N creates exactly 4,096 rows using SplitMix64 and integer-only
midpoint-stratified sampling. The fixed seed is `0x4853425f57424754`.
It contains 3,072 daylight and 1,024 night rows across March and September
2024 reference dates. It spans temperature, dew-point depression, wind,
longitude, tropical latitude, pressure, radiation, and direct fraction without
depending on network data or binary floating-point generation. Recipe
`generator-n-v2` rounds each longitude-adjusted UTC instant to its nearest exact
hour so the generated workload directly satisfies the fixed `utc-hour` target
configuration.

```sh
uv run hsb data build generator-n .hsb/data/generator-n
uv run hsb data verify generator-n .hsb/data/generator-n
```

The bundle contains `workload.csv`, `row-digests.csv`, and `manifest.json`.
Verification regenerates the expected bytes and requires exact equality.

## Local CSV

The local importer requires a UTF-8 source CSV and a closed JSON mapping:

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

### Prepared global ERA5 contract

Sharded campaigns consume schema `hsb-wbgt-era5-global-hourly-sharded-v1`.
Its canonical manifest declares one two-dimensional `land-mask` NetCDF artifact
and an ordered list of daily NetCDF artifacts. Every day contains exactly 24
UTC `valid_time` values and the `t2m`, `d2m`, `u10`, `v10`, `sp`, `ssrd`, and
`fdir` variables on the same descending-latitude, ascending `[-180, 180)`
longitude grid. All files are checksum-pinned and the inventory is closed.

The production monthly-to-daily preparation command is not yet implemented.
The format-v2 verifier and campaign execution path are available as the
foundation for that preparation step.

## Campaign input

`hsb campaign start` accepts all four built-in bundle formats. It identifies the
format from `manifest.json`, re-runs the corresponding verifier, and resolves
the executable artifact from the declaration rather than a filename guess.
Malformed, duplicate, absolute, traversing, symlinked, or missing executable
artifact paths are rejected before a campaign directory is created.

Generator N's declared `workload.csv` and local CSV's role-`data` artifact use
the canonical generated projection. NASA POWER's `workload` declaration and
ERA5's single role-`data` declaration select their realistic projections.
Prepared global ERA5 manifests select the format-v2 sharded path instead.

All acquisition and build outputs are exclusive: commands fail if the output
path already exists, preventing accidental overwrite of source or normalized
artifacts.

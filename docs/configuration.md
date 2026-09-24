# Configuration

Start with the [setup and quick start](../README.md#setup-from-a-clone), then
edit the YAML written by `uv run hsb init`. Commands here use the
checkout environment; with an installed wheel, use `hsb` instead of
`uv run hsb`.

The generated schema `9.0` file selects:

- one dataset preset, or strict local CSV input;
- WBGT and an ordered subset of the packaged targets;
- 2 m or 10 m wind for HeatStress, HeatStressR, and meteor;
- `urban`, `rural`, or `auto` native wind-height terrain for Argonne C, heatmetrics,
  HeatStress.jl, Kwodzicki pywbgt, lwbgt, and mdljts/wbgt; `auto` is the default and
  requires ERA5;
- one explicit run purpose: `comparison`, `decomposition`, or `performance`;
- resolved resource limits and optional timeout;
- Parquet result precision and floating-point encoding;
- optional pairwise analysis for comparison and decomposition purposes.

Every HeatStressBench run is a benchmark. The purpose names the evidence being
collected: `comparison` benchmarks numerical agreement, `decomposition` benchmarks
where implementation differences arise, and `performance` benchmarks native
calculation time. There is no generic `benchmark` purpose.

Comparison results carry independently status-bound `wbgt_c`, `tg_c`, and `tnwb_c`
values directly in `results.csv`; there is no component precursor or controller
rewrite. Decomposition runs retain the expanded `evidence.csv` instead and generate
`RUN/analysis/decomposition`. Performance units produce bounded JSON reports that
bind state records, and the run retains WBGT native-compute timing observations.

Authoritative WBGT is either the target's direct public WBGT result or its exact
target-defined composition of Tg, Tnwb, and air temperature. Meteor uses its public
Tg and Tnwb APIs and Thermofeel 2.3.0 uses the smallest version-pinned internal
component surface available; both preserve the target's expression and operation
order. Target recipes and capability records identify which strategy applies.

Input YAML, resolved run manifests, and unit records require contract version
`9.0` exactly. Other versions are rejected without migration or read-only
fallback and require the HeatStressBench revision that created them. Mutable
runtime state likewise requires `state.sqlite` format 4 exactly.

Unknown fields, invalid source revisions, incompatible purpose fields, invalid CSV
structure, unavailable credentials, Docker failures, and unwritable outputs are
reported before expensive work where possible. Valid ecosystem package versions
that are absent from the tested catalogue produce a warning and are attempted.

List packaged choices with:

```sh
uv run hsb datasets
uv run hsb targets
uv run hsb metrics
```

Each target has a small `versions.yaml` catalogue. Listed entries record exact
independent dataset and purpose coverage that completed execution and
result-contract verification.
Dataset providers are derived from preset IDs rather than duplicated. The YAML may
select any exact, syntactically valid package
version. After an unlisted version runs and verifies successfully, the run bundle
contains a complete replacement catalogue plus evidence under
`contribution/targets/<target>/`. The success output links either to a prefilled
GitHub issue or to the catalogue editor for a pull request. Packaged files are
never modified automatically.

## Initialization

Run `hsb init` in a terminal for a guided configuration. The first question chooses
the configuration path, defaulting to `.hsb/configs/run.yaml`. Every finite choice
displays its available values and default. Paths and dates are free-form inputs
with format guidance and validation. The final question chooses the run output
root, defaulting to `.hsb/runs`. Supplying positional `CONFIG` or `--output-root`
skips its corresponding question. If the selected config already exists,
interactive initialization asks whether to overwrite it before asking the remaining
questions; declining leaves it untouched. Non-interactive initialization refuses
existing configs unless `--overwrite` is supplied. The flag also skips the
confirmation in interactive use. Missing parent directories are created.
Initialization writes configuration only; it does not download remote data,
validate credentials, build images, or start Docker.

For scripts, specify the same selections as flags. An incomplete non-interactive
invocation fails without creating the output file:

```sh
hsb init .hsb/configs/run.yaml \
  --dataset generator-n \
  --purpose comparison \
  --output-root .hsb/runs
```

The complete initialization interface is:

```text
hsb init [CONFIG]
  [--dataset generator-n|decomposition-sweep|csv|nasa-power|era5-global]
  [--purpose comparison|decomposition|performance]
  [--dataset-path PATH]
  [--mapping PATH]
  [--from YYYY-MM-DD]
  [--to YYYY-MM-DD]
  [--output-root PATH]
  [--overwrite]
```

All relative paths entered through `hsb init`—the config, output root, CSV source,
CSV mapping, and existing NASA POWER or ERA5 acquisition—are interpreted relative
to the directory where `hsb init` is invoked. The generated YAML stores those paths
relative to its own parent so normal runtime resolution remains config-relative and
the file stays portable. Absolute inputs remain normalized absolute paths. For the
default config location, representative rewrites are:

| Init input | Stored in `.hsb/configs/run.yaml` |
|---|---|
| output root `.hsb/runs` | `../runs` |
| CSV source `observations.csv` | `../../observations.csv` |
| mapping `mapping.json` | `../../mapping.json` |
| acquisition `.hsb/acquired/era5-global/2025-01` | `../acquired/era5-global/2025-01` |

When editing YAML directly, relative paths are still resolved from the YAML file.
On Windows, if the config and an input are on different drives, initialization
stores the normalized absolute path because no relative representation exists.

Dataset fields are closed and provider-specific:

| Dataset | YAML selector | `path` | `mapping` | `date_from` / `date_to` | Purposes | Generated terrain |
|---|---|---|---|---|---|---|
| Generator N | `preset: generator-n` | No | No | No | comparison, performance | `urban` |
| Decomposition sweep | `preset: decomposition-sweep` | No | No | No | decomposition only | `urban` |
| Local CSV | `provider: csv` | Required file | Optional JSON | No | comparison, performance | `urban` |
| NASA POWER | `preset: nasa-power` | Optional acquisition | No | Required without `path`; optional paired window with `path` | comparison, performance | `urban` |
| ERA5 global | `preset: era5-global` | Optional acquisition | No | Required without `path`; optional paired window with `path` | comparison, performance | `auto` |
| NetCDF | `provider: netcdf` | Defined by schema | No | No | Not executable | N/A |

Exactly one of `dataset.preset` or `dataset.provider` is required. Stored relative
paths are resolved from the configuration file. `date_from` and `date_to` are
inclusive, must use `YYYY-MM-DD`, and must appear together. For NASA POWER and
ERA5, omitting `path` records a range for acquisition by the normal run flow;
supplying `path` reuses an acquisition and makes the date pair an optional execution
window.

### Dataset examples

Generator-N comparison:

```sh
hsb init generated.yaml --dataset generator-n --purpose comparison
```

Decomposition selects its required dataset automatically:

```sh
hsb init decomposition.yaml --purpose decomposition
```

Canonical local CSV needs no mapping. Non-canonical headers, constants, or units
may be described by an optional JSON mapping:

```sh
hsb init csv.yaml --dataset csv --purpose comparison \
  --dataset-path observations.csv

hsb init mapped-csv.yaml --dataset csv --purpose comparison \
  --dataset-path observations.csv --mapping mapping.json
```

The mapping binds every canonical field exactly once through `columns` or
`constants`. `units` declares only source units that differ from the canonical
schema; extra source columns are ignored and recorded:

```json
{
  "format_version": 1,
  "columns": {
    "row_id": "record_id",
    "air_temperature_c": "temperature_k",
    "dew_point_c": "dewpoint_k",
    "wind_speed_m_s": "wind",
    "solar_radiation_w_m2": "solar",
    "timestamp_utc": "time",
    "longitude_deg_east": "longitude",
    "latitude_deg_north": "latitude",
    "direct_fraction": "direct_fraction"
  },
  "constants": {
    "pressure_hpa": "1013.25"
  },
  "units": {
    "air_temperature_c": "K",
    "dew_point_c": "K"
  }
}
```

NASA POWER or ERA5 may record dates for later acquisition:

```sh
hsb init nasa.yaml --dataset nasa-power --purpose comparison \
  --from 2025-01-01 --to 2025-01-31

hsb init era5.yaml --dataset era5-global --purpose comparison \
  --from 2025-01-01 --to 2025-01-31
```

Or reuse an existing acquisition, optionally restricting its execution window:

```sh
hsb init era5-existing.yaml --dataset era5-global --purpose comparison \
  --dataset-path .hsb/acquired/era5-global/2025-01 \
  --from 2025-01-08 --to 2025-01-14
```

ERA5 initialization defaults `analysis.pairwise` to `false` because its gridded
result volume makes pairwise report generation comparatively expensive. Set it
to `true` explicitly when the report is required. Other comparison datasets
continue to default it to `true`.

Performance works with Generator N, CSV, NASA POWER, or ERA5. Initialization
emits five rounds, one warmup cycle, one measured cycle, no CPU affinity, and no
pairwise analysis:

```sh
hsb init performance.yaml --dataset generator-n --purpose performance
```

## Wind controls

Canonical generated, CSV, decomposition, and ERA5 wind is 10 m. HeatStress,
HeatStressR, and meteor default to `wind_height_m: 2`; their host-side projection
uses `thermofeel.calculate_wind_speed_2m_liljegren` with earthkit-meteo solar
geometry. Set their YAML field to `10` for sensitivity runs. Targets with an
internal conversion always receive 10 m wind and do not accept this field. NASA
POWER stores both `WS2M` and `WS10M`: the three configurable targets select native
`WS2M`, while all other targets continue to receive `WS10M`.

Argonne C, heatmetrics, HeatStress.jl, Kwodzicki pywbgt, lwbgt, and mdljts/wbgt accept
`wind_terrain: urban`, `rural`, or `auto`; omission defaults to `auto`.
ERA5 auto uses the mode of GURS 2020 settlement classes in each ERA5 cell,
ignoring nodata. Urban wins ties; cells without settlements use rural terrain.
Generated, CSV, NASA POWER, and decomposition runs require explicit `urban` or
`rural`; `hsb init` writes `urban` for its generated-data starter configuration.
Thermofeel and Kong-Huber PyWBGT retain their
native urban conversion. HeatStress, HeatStressR, and meteor retain the host-side
urban conversion and do not accept `wind_terrain`.

The six configurable-terrain Liljegren targets use
`vertical_temperature_difference_c: 1` for realistic workloads whose source dataset
does not provide a vertical temperature profile. This is a nominal positive
upper-minus-lower value representing a nocturnal near-surface inversion, not an
observed or estimated inversion strength. The SRDT stability classifier consumes only
its sign and only at night. The sign assumption is grounded in documented nocturnal
stable-boundary-layer and near-surface-inversion behavior ([Sun et al.,
2015](https://doi.org/10.1002/2015RG000487); [Kaiser et al.,
2020](https://doi.org/10.1175/JAS-D-19-0287.1)).

See [terrain data details](data.md#automatic-era5-wind-terrain) for raster
acquisition, caching, and GDAL requirements.

## Result storage

Retained comparison Parquet defaults to `float32` for `wbgt_c`, `tg_c`, and
`tnwb_c`, with ByteStreamSplit encoding and Zstd level 3 compression. Adapters
continue computing and emitting CSV at native precision; optional diagnostic
Parquet remains float64. Override retained result storage independently:

```yaml
run:
  parquet:
    float_type: float64
    float_encoding: plain
```

## Performance purpose

Set `run.purpose: performance`, set `analysis.pairwise: false`, remove `run.cycles`,
and add:

```yaml
performance:
  rounds: 5
  warmup_cycles: 1
  cycles: 1
  cpu: null
```

Calibration, warmups, measured cyclic ordering, retries, output validation, and
summaries use the same execution-unit boundary, run manifest, target images,
dataset resolver, and `state.sqlite` as other purposes. The primary metric is time
inside the target-native calculation; container wall time is retained separately.
Results are written below `results/performance/`.

## Advanced commands

Low-level `hsb data ...`, `hsb target ...`, and `hsb catalog ...` commands are
available for acquisition, image, adapter, and packaged-resource diagnosis.
Normal execution does not require manual dataset preparation, image building,
or explicit image mappings.

See [run artifacts and reproducibility](runs.md), [target behavior](targets.md),
and [WBGT analysis](wbgt.md) for the result contracts.

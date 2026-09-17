# Configuration

Start with the [setup and quick start](../README.md#setup-from-a-clone), then
edit the YAML written by `uv run hsb init run.yaml`. Commands here use the
checkout environment; with an installed release wheel, use `hsb` instead of
`uv run hsb`.

The generated schema `9.0` file selects:

- one dataset preset, or strict local CSV input;
- WBGT and an ordered subset of the packaged targets;
- 2 m or 10 m wind for HeatStress, HeatStressR, and meteor;
- `urban`, `rural`, or `auto` native wind-height terrain for HeatStress.jl, Argonne C,
  mdljts/wbgt, and Kwodzicki pywbgt; `auto` is the default and requires ERA5;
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

## Wind controls

Canonical generated, CSV, decomposition, and ERA5 wind is 10 m. HeatStress,
HeatStressR, and meteor default to `wind_height_m: 2`; their host-side projection
uses `thermofeel.calculate_wind_speed_2m_liljegren` with earthkit-meteo solar
geometry. Set their YAML field to `10` for sensitivity runs. Targets with an
internal conversion always receive 10 m wind and do not accept this field. NASA
POWER stores both `WS2M` and `WS10M`: the three configurable targets select native
`WS2M`, while all other targets continue to receive `WS10M`.

HeatStress.jl, Argonne C, mdljts/wbgt, and Kwodzicki pywbgt accept
`wind_terrain: urban`, `rural`, or `auto`; omission defaults to `auto`.
ERA5 auto uses the mode of GURS 2020 settlement classes in each ERA5 cell,
ignoring nodata. Urban wins ties; cells without settlements use rural terrain.
Generated, CSV, NASA POWER, and decomposition runs require explicit `urban` or
`rural`; `hsb init` writes `urban` for its generated-data starter configuration.
Thermofeel and Kong-Huber PyWBGT retain their
native urban conversion. HeatStress, HeatStressR, and meteor retain the host-side
urban conversion and do not accept `wind_terrain`.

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

# HeatStressBench

HeatStressBench is a local application for executing and comparing nine outdoor
Wet Bulb Globe Temperature (WBGT) implementations. It resolves data, target
versions, target-effective scientific controls, images, execution, verification,
and optional pairwise analysis from one strict YAML file.

It does not certify implementations, define a normative WBGT equation, or imply
that agreement establishes correctness.

## Installation

HeatStressBench supports CPython 3.11 through 3.14. Target execution also requires
a running Docker daemon using Linux containers. Releases are distributed through
[GitHub Releases](https://github.com/zyf0717/HeatStressBench/releases), not PyPI.
Download the release wheel, then install the comparison and analysis capabilities:

```sh
uv tool install "./heatstressbench-1.0.0-py3-none-any.whl[analysis]"
```

NASA POWER comparison output additionally requires the `parquet` extra; ERA5
requires the `era5` extra. For development from a checkout, use:

```sh
uv sync --locked --all-extras --dev
```

The current v1 qualification scope is Linux x86-64. Other hosts remain
unqualified for target execution until their end-to-end evidence is recorded:

| Host | Target container | Qualification |
|---|---|---|
| Linux x86-64 | `linux/amd64` | Nine-target integration qualified; final release gate required |
| Windows 11 x86-64 with Docker Desktop | `linux/amd64` | Controller CI; target end-to-end qualification pending |
| macOS Apple Silicon | `linux/arm64/v8` | Controller CI; native target end-to-end qualification pending |

Numerical identity is required for deterministic reruns on the same platform,
not between CPU architectures.
See [RELEASING.md](RELEASING.md) for the cross-host qualification procedure.

## Quick start

```sh
hsb --version
hsb init run.yaml
hsb validate run.yaml
hsb run run.yaml
```

`hsb init` produces a concise comparison configuration using a small generated
dataset, all nine default target versions, WBGT, and pairwise analysis. Edit `dataset`,
`targets`, and `run.output_root` as needed.

Relative input and output paths are resolved from the YAML file. The generated
default is `output_root: .hsb/runs`. Each execution creates a unique, non-overwritten
child below that root using local time (`wbgt-comparison-YYYYMMDD-HHMMSS`) and
prints its exact path. A same-second collision receives `-1`, then `-2`; existing
runs are never reused or overwritten.

Inspect or continue a run with:

```sh
uv run hsb status .hsb/runs/wbgt-comparison-20250809-120000
uv run hsb resume .hsb/runs/wbgt-comparison-20250809-120000
uv run hsb verify .hsb/runs/wbgt-comparison-20250809-120000 --workers 8
uv run hsb analyze .hsb/runs/wbgt-comparison-20250809-120000
```

Use `--json` on primary commands for structured automation output.

## User model

```mermaid
flowchart LR
    data["Choose data"] --> targets["Choose targets"]
    targets --> validate["Validate configuration"]
    validate --> run["Run or resume"]
    run --> inspect["Verify and inspect results"]
```

The editable YAML records intent. `run-manifest.json` is the write-once resolved
execution authority. `state.sqlite` is the disposable, controller-owned mutable
checkpoint store.
`bundle-manifest.json` is the content-addressed terminal artifact inventory. Run
outputs retain their producer-assigned permissions; recorded hashes, not read-only
mode bits, provide tamper evidence. The exact input YAML bytes are retained as
`input.yaml`.

The stable v1 public surface is the documented `hsb` CLI, schema-9.0 YAML, and
documented run/result artifacts. Modules below `heatstressbench.app` and
`heatstressbench.framework` are internal and may change without compatibility
guarantees.

Resume is manifest-authoritative and idempotent. It skips shards whose result
verification is already checkpointed, retries only incomplete target units, and
reports an already completed run without re-reading large results. Fast resume
checks safe regular-file paths and recorded byte sizes. `hsb verify` rehashes and
validates complete artifacts when an independent integrity check is needed.
Its optional `--workers N` limit is invocation-scoped and is not part of the
write-once execution manifest.

## Configuration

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

## Data

Packaged presets are `generator-n`, `nasa-power`, `era5-global`, and the
advanced `decomposition-sweep` design. Local CSV can use exact canonical headers or an
explicit mapping JSON. NetCDF has a schema boundary but is intentionally not
executable in this release.

ERA5 requires the `era5` extra and CDS credentials:

```sh
uv sync --extra era5 --extra analysis
uv run hsb doctor run.yaml
```

Acquire any inclusive calendar-month range supported by the upstream source:

```sh
uv run hsb data acquire era5-global .hsb/acquired/era5-global/2024-12_to_2025-01 \
  --from 2024-12 --to 2025-01
uv run hsb data acquire nasa-power .hsb/acquired/nasa-power/2024-12_to_2025-01 \
  --from 2024-12 --to 2025-01
```

Only canonical `YYYY-MM` values are accepted. ERA5 begins at `1940-01`; NASA
POWER hourly UTC data begins at `2001-01`. The providers decide upper-range
availability. Interrupted NASA POWER acquisitions retain verified monthly responses in
an adjacent `.OUTPUT.partial` directory; rerun the identical command to resume. An
existing ERA5 acquisition or current NASA POWER acquisition or bundle can be
reused without credentials. NASA POWER inputs created before the dual-height
contract must be re-downloaded to a new path because they lack `WS2M`. Point the
preset at its directory (or at a file inside it) and
optionally select an inclusive daily execution window:

```yaml
dataset:
  preset: nasa-power
  path: .hsb/acquired/nasa-power/2001-01_to_2025-12
  date_from: 2025-01-01
  date_to: 2025-12-31
```

NASA POWER comparison runs require `uv sync --extra parquet` and write one
Parquet result per target per year below
`results/YYYY/0001/TARGET/results.parquet`. Performance purpose retains one
combined CSV workload per target.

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

The first ERA5 auto run downloads and verifies the approximately 760 MB raster
under `.hsb/cache/gurs/11160893/`. To populate that cache beforehand, run
`uv run --extra era5 hsb-gurs-download`. Aggregation uses bounded memory and is
cached per grid. Each run stores its small boolean mask for verification and
replay. Auto aggregation requires Rasterio linked to GDAL 3.11 or newer; standard
current wheels provide this on Python 3.12 or newer. Explicit terrain settings
continue to work with older GDAL. See [terrain data details](docs/data.md#automatic-era5-wind-terrain).

Automatic global acquisitions are retained under
`.hsb/acquired/era5-global/FROM_to_TO` by default.
A manifest-only run can be relocated independently of its large source:

```sh
hsb run RUN/run-manifest.json --dataset-source /data/era5-range
hsb resume RUN --dataset-source /data/era5-range
```

Locations are supplied at execution time; the recorded content ID remains the
authority.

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

See [Architecture](docs/architecture.md), [Data](docs/data.md),
[Runs and reproducibility](docs/runs.md), [Execution](docs/execution.md),
[Targets](docs/targets.md), [WBGT analysis](docs/wbgt.md), and
[Contributing](CONTRIBUTING.md).

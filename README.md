# HeatStressBench

HeatStressBench is a command-line application for executing and comparing six
outdoor Wet Bulb Globe Temperature (WBGT) implementations. It provides six
input profiles, upstream-pinned target recipes, isolated container adapters,
manifest-backed six-target campaigns, and four analysis workflows.

It answers exploratory questions about result coverage, numeric differences,
anchor-conditional input decomposition, fixed NIOSH work/rest classifications, and adapter timing. It does **not**
certify implementations, define a normative equation, validate against
observations, or imply that agreement establishes correctness.

## Repository contents

| Path | Responsibility |
|---|---|
| `src/heatstressbench/framework` | Canonical records, atomic writes, resumable state, and isolated process execution |
| `src/heatstressbench/app/data` | Generator N, local CSV, NASA POWER, and ERA5 acquisition/build/verification |
| `src/heatstressbench/app/wbgt` | Projection, result transport, comparison, performance, and NIOSH analysis |
| `src/heatstressbench/app/campaigns` | Resumable serial and bounded-shard campaign execution, verification, and analysis |
| `src/heatstressbench/app/resources` | Packaged profiles, targets, configurations, capabilities, and run definitions |
| `tests` | Offline unit, contract, resource, campaign, and CLI tests |

The application has no mandatory runtime dependencies beyond Python. ERA5
support is optional. Docker is required only to build or execute targets;
target packages are never installed into HeatStressBench's Python environment.

## Quick start

Python 3.11 or newer is supported. Python 3.12 is the recommended and tested
development version. [uv](https://docs.astral.sh/uv/) manages the environment.

```sh
uv sync --locked
uv run hsb info
uv run hsb data list
uv run hsb target list
uv run hsb run list
```

Build and verify Generator N:

```sh
uv run hsb data build generator-n .hsb/data/generator-n
uv run hsb data verify generator-n .hsb/data/generator-n
```

Build and verify the deterministic decomposition sweep:

```sh
uv run hsb data build decomposition-sweep .hsb/data/decomposition-sweep
uv run hsb data verify decomposition-sweep .hsb/data/decomposition-sweep
```

Commands emit JSON to standard output and target process output to standard
error. Metadata is stored with the artifact it describes: dataset manifests,
run `state.json`, adapter result manifests, and campaign `campaign.json`. There
is no detached evidence or pin store.

## End-to-end model

```text
profile -> acquisition (remote only) -> verified dataset bundle or descriptor
        -> format-v1 projection or format-v2 direct shard materialization
        -> six isolated target executions
        -> campaign.json + durable CSV or Parquet target results
        -> pairwise/consequence/performance workflow -> optional report
```

`target check` executes one already projected workload. `campaign start`
verifies one supported dataset bundle, resolves all six image references to
immutable Docker IDs, and attempts every target. Format-v1 campaigns persist
projected workloads and execute targets sequentially. Format-v2 global ERA5
campaigns vectorize bounded NetCDF slices directly into transient container-ready
CSVs while a separate bounded pool executes shards. Analysis workflows consume
existing results; they do not execute images.

## Command surface

```text
hsb [--work-root PATH] info
hsb data list
hsb data acquire PROFILE OUTPUT
hsb data build PROFILE OUTPUT [provider inputs]
hsb data verify PROFILE BUNDLE
hsb target list
hsb target show TARGET
hsb target prepare TARGET --image TAG [--source PATH] [--variant VARIANT] [--build-arg NAME=VALUE]...
hsb target check TARGET [--image IMAGE --workload CSV --configuration CONFIG] [--cycles N] [--timeout SECONDS]
hsb campaign start DATASET OUTPUT --image TARGET=IMAGE... [--target TARGET]... [--cycles N] [--timeout SECONDS] [--max-rows-per-shard N] [--materializers N] [--workers N] [--verification-workers N] [--diagnostics] [--date-from DATE --date-to DATE]
hsb campaign resume OUTPUT [--dataset PATH] [--verification-workers N]
hsb campaign verify OUTPUT [--dataset PATH] [--verification-workers N]
hsb campaign analyze OUTPUT [--output PATH] [--overwrite]
hsb run list
hsb run validate DEFINITION
hsb run start DEFINITION --input NAME=PATH... [--workspace PATH]
hsb run resume WORKSPACE
hsb run report WORKSPACE OUTPUT
```

`PROFILE`, `TARGET`, configuration, and run-definition arguments accept a
packaged ID or `path:<definition.json>`. Workflow inputs are direct filesystem
paths. Target-check staging under `.hsb/work` is removed after every check.
Durable workflow state defaults under `.hsb/runs` or an explicit `--workspace`.

See [Architecture](docs/architecture.md), [Data profiles](docs/data.md),
[Targets](docs/targets.md), [Campaigns](docs/campaigns.md),
[Execution](docs/execution.md), and [WBGT workflows](docs/wbgt.md).

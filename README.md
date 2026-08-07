# HeatStressBench

HeatStressBench is an exploratory command-line application for executing and
comparing six outdoor Wet Bulb Globe Temperature (WBGT) implementations. It
provides manifest-defined data profiles, pinned target recipes, isolated
container adapters, resumable campaigns, and analysis workflows.

It does not certify implementations, define a normative equation, validate
against observations, or imply that agreement establishes correctness.

## Design

The application is deliberately small at its control boundaries:

- packaged or `path:` JSON manifests select explicit built-in handlers;
- handlers validate only fields they consume, so manifests can be extended;
- artifact paths, digests, schemas, and result coverage are integrity checks;
- source, target-recipe, upstream, and image-platform drift are advisory audit
  findings and do not block verification or execution;
- every dataset uses the same shard-aware campaign engine;
- single-shard workloads persist adapter-native CSV results;
- datasets planned as multiple shards, currently global ERA5, persist Parquet;
- PyArrow is imported only by Parquet transport, multi-shard ERA5
  materialization, or analysis code.

The application has no mandatory runtime dependencies beyond Python. Docker is
needed only to build or execute targets. Install `parquet` for Parquet transport,
`era5` for ERA5 acquisition/materialization, and `analysis` for reports.

## Repository contents

| Path | Responsibility |
|---|---|
| `src/heatstressbench/framework` | Atomic records, safe paths, resumable state, process execution |
| `src/heatstressbench/app/data` | Manifest-selected acquisition, build, verification, and dataset adapters |
| `src/heatstressbench/app/campaigns` | Unified preparation, execution, resume, verification, audit, and analysis |
| `src/heatstressbench/app/results.py` | Lazy CSV and Parquet result-store selection |
| `src/heatstressbench/app/resources` | Profiles, targets, configurations, capabilities, and workflows |
| `tests` | Offline unit, contract, campaign, resource, and CLI tests |

## Quick start

Python 3.11 or newer is supported. Python 3.12 is the recommended development
version.

```sh
uv sync --locked
uv run hsb info
uv run hsb doctor
uv run hsb catalog list profiles
uv run hsb catalog list targets
uv run hsb catalog list runs

uv run hsb data build generator-n .hsb/data/generator-n
uv run hsb data verify generator-n .hsb/data/generator-n
```

Commands emit compact JSON to standard output. Dataset `manifest.json`, workflow
`state.json`, adapter result manifests, and campaign `campaign.json` live beside
the artifacts they describe.

## Command surface

```text
hsb [--work-root PATH] info
hsb [--work-root PATH] doctor [--profile PROFILE]
hsb catalog list KIND
hsb catalog show KIND ID_OR_PATH_REFERENCE

hsb data acquire PROFILE OUTPUT
hsb data build PROFILE OUTPUT [--source PATH] [--mapping PATH] [--source-notes PATH] [--rows N]
hsb data verify PROFILE BUNDLE

hsb target inspect TARGET
hsb target build TARGET IMAGE [--source PATH] [--variant VARIANT] [--build-arg NAME=VALUE]...
hsb target run TARGET IMAGE WORKLOAD CONFIGURATION [--cycles N] [--timeout SECONDS]

hsb workflow start DEFINITION --input NAME=PATH... [--workspace PATH]
hsb workflow resume WORKSPACE
hsb workflow report WORKSPACE OUTPUT

hsb campaign start DATASET OUTPUT --image TARGET=IMAGE... [--target TARGET]... [options]
hsb campaign resume OUTPUT [--dataset PATH] [--verification-workers N]
hsb campaign verify OUTPUT [--dataset PATH] [--verification-workers N]
hsb campaign audit OUTPUT
hsb campaign analyze OUTPUT [--output PATH] [--overwrite]
```

`KIND` is one of `configurations`, `profiles`, `runs`, `targets`, or `wbgt`.
Definitions accept a packaged ID or `path:/absolute/or/relative/file.json`.
Handlers are explicit Python registrations; manifests do not load arbitrary
modules or entry points.

See [Architecture](docs/architecture.md), [Data profiles](docs/data.md),
[Targets](docs/targets.md), [Campaigns](docs/campaigns.md),
[Execution](docs/execution.md), and [WBGT workflows](docs/wbgt.md).

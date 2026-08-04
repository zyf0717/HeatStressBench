# HeatStressBench

HeatStressBench is a command-line application for running and comparing six
implementations of outdoor Wet Bulb Globe Temperature (WBGT) calculations. It
provides deterministic and model-derived input profiles, pinned target recipes,
container adapters, four analysis workflows, and a local evidence store.

The project answers operational questions such as:

- Do two implementations return a value for the same input rows?
- How large are their signed, absolute, and symmetric relative differences?
- Do implementation differences change a frozen NIOSH work/rest classification?
- How long does each adapter take under a cyclic execution schedule?

It does **not** certify an implementation, designate a normative equation,
validate results against observations, or establish that agreement implies
correctness. Every command and derived artifact is marked exploratory.

## Repository contents

| Path | Responsibility |
|---|---|
| `src/heatstressbench/framework` | Canonical JSON records, evidence storage, resumable state, and isolated process execution |
| `src/heatstressbench/app/data` | Generator N, local CSV, NASA POWER, and ERA5 acquisition/build/verification |
| `src/heatstressbench/app/wbgt` | Result transport, pairwise comparison, realistic-input projection, performance, and NIOSH analysis |
| `src/heatstressbench/app/resources` | Packaged profile, target, configuration, capability, and run definitions |
| `src/heatstressbench/app/cli.py` | The supported public interface (`hsb`) |
| `tests` | Offline unit, contract, resource, and CLI tests |

The application package has no mandatory runtime dependencies beyond Python.
ERA5 support is optional. Docker is required only to build or execute evaluated
targets; target packages are never installed into the HeatStressBench Python
environment.

## Quick start

Python 3.11–3.14 and [uv](https://docs.astral.sh/uv/) are supported. Target
runtimes and packages are isolated in their Docker images and do not constrain
the host Python version.

```sh
uv sync --locked
uv run hsb info
uv run hsb data list
uv run hsb target list
uv run hsb run list
```

Build and verify the deterministic 4,096-row Generator N workload:

```sh
uv run hsb data build generator-n .hsb/generator-n
uv run hsb data verify generator-n .hsb/generator-n
```

Commands emit JSON to standard output and progress or target process output to
standard error. Mutating commands record terminal success or failure under
`.hsb/evidence` by default; successful commands return a `record:<id>` reference. Use
`--no-evidence` for disposable work or `--pin NAME` to create an immutable name
for the resulting evidence closure.

## End-to-end model

```text
profile definition
    -> acquisition (remote profiles only)
    -> normalized dataset/workload bundle
    -> target-specific projection and container adapter
    -> results.csv + result-manifest.json
    -> comparison, consequence, or performance result
    -> optional Markdown report and local evidence record
```

The six packaged targets are HeatStress, HeatStressR, HeatStress.jl, Liljegren
C, pywbgt, and thermofeel. Their source revisions, observed runtime environments,
adapter behavior, and configuration differences are described in
[Target recipes](docs/targets.md).
The available datasets and acquisition requirements are described in
[Data profiles](docs/data.md), and runnable analyses in
[WBGT comparison](docs/wbgt.md).

## Command surface

```text
hsb [--evidence-root PATH] info
hsb data list
hsb data acquire PROFILE OUTPUT [--no-evidence | --pin NAME]
hsb data build PROFILE OUTPUT [provider inputs] [--no-evidence | --pin NAME]
hsb data verify PROFILE BUNDLE [--no-evidence | --pin NAME]
hsb target list
hsb target show TARGET
hsb target prepare TARGET --image TAG [--source PATH] [--variant VARIANT]
hsb target check TARGET [--image IMAGE --workload CSV --configuration CONFIG]
hsb run list
hsb run validate DEFINITION
hsb run start DEFINITION --input NAME=REF... [--workspace PATH]
hsb run resume WORKSPACE
hsb run report WORKSPACE OUTPUT
hsb evidence list
hsb evidence show record:ID|pin:NAME
hsb evidence verify record:ID|pin:NAME
hsb evidence pin record:ID|pin:NAME --name NAME
```

`PROFILE`, `TARGET`, configuration, and run-definition arguments accept a
packaged ID or `path:/absolute/or/relative/definition.json`. Run bindings accept
`path:<path>`, `record:<id>`, or `pin:<name>`. A record or pin used as a run
input must expose exactly one top-level artifact.

See [Architecture](docs/architecture.md), [Execution](docs/execution.md), and
[Local evidence](docs/evidence.md) for the detailed contracts and failure model.

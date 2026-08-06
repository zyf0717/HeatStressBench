# WBGT workflows

HeatStressBench contains four explicit workflows. A run definition selects one
workflow and names its required inputs; it cannot load new application code.

```sh
uv run hsb run list
uv run hsb run validate numeric-comparison
```

Workflow bindings are direct paths: `--input NAME=PATH`. Numeric result inputs
are adapter result directories containing `results.csv` and
`result-manifest.json`. Digests, row count/order/identity, statuses, and finite
successful values are validated before analysis.

## Numeric comparison

Required inputs: `left`, `right`.

```sh
uv run hsb run start numeric-comparison \
  --input left=.hsb/campaigns/example/results/heatstress \
  --input right=.hsb/campaigns/example/results/heatstress-r \
  --workspace .hsb/runs/a-vs-b
```

Rows join by cycle and row ID. Output retains unmatched and non-success rows and
reports signed, absolute, and symmetric relative differences. There is no
tolerance-based pass/fail gate.

## Realistic comparison

Required inputs: `dataset`, `left`, `right`.

The workflow resolves dataset type and executable input from `manifest.json`:
NASA POWER's declared `workload` artifact or a non-sharded ERA5 bundle's single
artifact with role `data`. It projects all six target inputs, validates source
maps, resolves harmonized capability cohorts, and verifies effective controls.
Global format-v2 ERA5 campaigns instead use `hsb campaign analyze` over their
durable Parquet results.

`left` and `right` must already have been executed against the corresponding
projections. The workflow performs analysis, not target execution. A campaign
can create the six result bundles, after which selected pairs can be supplied
here.

## Consequence analysis

Required inputs: `identities`, `left`, `right`.

The identities CSV contains `row_id`, `location_id`, and `window_id`. Successful
WBGT values are projected through a fixed NIOSH RAL/REL grid across acclimation,
metabolic rate, and duty category. It reports threshold flips, category changes,
coverage, transitions, and work-minute differences. This is exploratory
consequence projection, not occupational safety advice.

## Performance

Required inputs: `plan`, `workload`.

The plan declares workload rows, cycles, rounds, optional CPU, and targets with
immutable image IDs and configuration paths. Target order rotates each round.
The result includes raw timing, summary statistics, throughput, and a
deterministic percentile-bootstrap interval. Progress is resumable.

## Completion and reporting

A successful workflow writes `<workspace>/artifacts/result.json`.

```sh
uv run hsb run report .hsb/runs/a-vs-b .hsb/reports/a-vs-b.md
```

The JSON result is authoritative; Markdown is a concise view. Generated and
model-derived inputs are not empirical validation.

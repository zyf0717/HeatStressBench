# WBGT workflows

HeatStressBench contains four explicit workflows. A run definition selects one
workflow and names its required inputs; it cannot load new application code.

```sh
uv run hsb catalog list runs
uv run hsb catalog show runs numeric-comparison
```

Workflow bindings are direct paths: `--input NAME=PATH`. Numeric result inputs
are adapter result directories containing `results.csv` and
`result-manifest.json`. Digests, row count/order/identity, statuses, and finite
successful values are validated before analysis.

## Numeric comparison

Required inputs: `left`, `right`.

```sh
uv run hsb workflow start numeric-comparison \
  --input left=.hsb/campaigns/example/results/all/0001/heatstress \
  --input right=.hsb/campaigns/example/results/all/0001/heatstress-r \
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
Global multi-shard ERA5 campaigns instead use `hsb campaign analyze` over their
durable Parquet results.

`left` and `right` must already have been executed against the corresponding
projections. The workflow performs analysis, not target execution. A campaign
can create the six result bundles, after which selected pairs can be supplied
here.

## Hierarchical decomposition

Synthetic decomposition treats recorded target WBGT as authoritative Level 0.
Level 1 attributes each mutually successful pairwise difference exactly to
`0.2*ΔTg` and `0.7*ΔTnwb`; analysis fails if the residual exceeds `1e-3 °C`.
Level 2 runs anchor-conditional main effects and only declared mechanism-specific
interactions separately for Tg and Tnwb. Whole-WBGT factor contrasts are
secondary and are not global factor-importance estimates.

Probe quantities such as effective wind, pressure, solar state, humidity, and
target-formula saturation pressure are labelled `target-native/replayed`.
Reconstructed longwave, absorbed shortwave, pressure-margin, and vapour-ratio
quantities are labelled `derived-comparable-diagnostic`; reports do not describe
them as direct target internals.

The decomposition stops once a material discrepancy is attributable to a
comparable preprocessing, physical-forcing, component-kernel, or solver/domain
mechanism. Lower-level subterms are investigated only when necessary to resolve
an otherwise unexplained material discrepancy.

Synthetic contribution summaries are stratified as reference,
implementation-boundary, physical-stress, solver-pathology, and an explicitly
labelled all-designed-case engineering aggregate. They do not estimate
real-world occurrence. Separate ERA5/NASA analysis supplies realistic prevalence
and magnitude, NIOSH analysis supplies practical consequences, and performance
analysis supplies computational implications.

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
uv run hsb workflow report .hsb/runs/a-vs-b .hsb/reports/a-vs-b.md
```

The JSON result is authoritative; Markdown is a concise view. Generated and
model-derived inputs are not empirical validation.

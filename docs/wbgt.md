# WBGT workflows

HeatStressBench contains four explicit workflows. A run definition selects one
workflow and names its required inputs; it cannot load new application code.

```sh
uv run hsb run list
uv run hsb run validate numeric-comparison
```

## Result bundles

Numeric workflows consume adapter result directories containing
`results.csv` and `result-manifest.json`. The results digest declared by the
manifest, row count, row order, identities, status vocabulary, and finite
successful values are checked before analysis. There is no tolerance-based
pass/fail gate.

Input references have one of three forms:

```text
path:/absolute/or/relative/path
record:<evidence-record-id>
pin:<evidence-pin-name>
```

## Numeric comparison

Required inputs: `left`, `right`.

```sh
uv run hsb run start numeric-comparison \
  --input left=path:.hsb/results/target-a \
  --input right=path:.hsb/results/target-b \
  --workspace .hsb/work/a-vs-b
```

Rows are joined by cycle and row ID. Comparable rows report left-minus-right
signed difference, absolute difference, and symmetric relative difference.
Unmatched rows and every pair of non-success statuses are retained. The summary
reports coverage and status counts plus mean signed/absolute and maximum
absolute/relative differences when comparable rows exist.

The packaged definition labels operands `left` and `right`. A local format-v1
run definition may add `"targets": ["actual-left-id", "actual-right-id"]` to
carry concrete target names in the result.

## Realistic comparison

Required inputs: `dataset`, `left`, `right`.

This workflow first performs numeric comparison, then reads the dataset manifest.
NASA POWER bundles declare a `workload` artifact and ERA5 bundles declare a
`data` artifact; the manifest schema selects the corresponding projection
profile. The workflow projects that source for all six targets, validates
projection-to-source maps, resolves harmonized capability cohorts, and verifies
effective-control projections against packaged configuration definitions. The
result records the dataset path, selected profile, cohort status, projection
records, and control-value digests.

The `left` and `right` result bundles must already correspond to the relevant
target projections. The workflow validates their numeric transport but does not
execute target images itself. HeatStressBench currently has no public command
that orchestrates projection and execution across all six targets.

## Consequence analysis

Required inputs: `identities`, `left`, `right`.

The identities CSV must contain `row_id`, `location_id`, and `window_id`.
For each successful WBGT result, the workflow applies a fixed NIOSH RAL/REL
grid for acclimatized and unacclimatized workers; light, moderate, and heavy
metabolic rates; and 60/45/30/15-minute duty categories. It reports threshold
flips, duty-category changes, weather-hour coverage, transitions, and work-minute
differences between targets. Non-success target rows remain unavailable rather
than being assigned a category.

This is a consequence projection over fixed formulas, not occupational safety
advice or validation of the underlying WBGT value.

## Performance

Required inputs: `plan`, `workload`.

The plan declares a format version, workload row count, cycles, measured and
optional warm-up rounds, optional CPU, and one or more targets with immutable
`sha256:` image IDs and run-configuration paths. Each target is calibrated with
a 7,200-second ceiling. The common measured timeout is five times the slowest
calibration, with a 300-second minimum.

Target order rotates each round to distribute order effects. Every invocation
must return successful output for every logical evaluation. The result reports
raw samples, min/median/mean/max duration, mean throughput, and a deterministic
10,000-resample percentile bootstrap interval for mean duration (seed
`20260730`). Completed invocations are checkpointed for interruption recovery.

## Completion and reporting

A successful run writes `<workspace>/artifacts/result.json`. Generate a concise
Markdown view of the workflow's primary summary with:

```sh
uv run hsb run report .hsb/work/a-vs-b .hsb/reports/a-vs-b.md
```

The JSON result remains the authoritative detailed output; the Markdown report
contains only the selected summary. Pairwise agreement is descriptive, and
generated or model-derived inputs are not empirical validation.

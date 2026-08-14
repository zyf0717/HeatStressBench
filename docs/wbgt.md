# WBGT analysis

WBGT is the only executable metric in schema version 1. The architecture records
metric and operation identity explicitly but does not add a premature generic
metric execution layer.

Generic pairwise analysis is enabled only by `analysis.pairwise: true`. It streams CSV
or Parquet results, evaluates every enabled target pair, preserves non-OK status
combinations, and emits summary, status, and bounded outlier tables. Analysis
failure preserves successfully verified target results and can be retried with
`hsb analyze RUN`.

Decomposition is an advanced dataset preset whose comparison adapters emit
`results.csv` and `components.csv` in one target-container invocation. Component
validation and controller-side decomposition analysis are mandatory for those
comparison runs, independent of the generic pairwise option. Performance runs
remain WBGT-only.

# WBGT analysis

WBGT is the only executable metric in schema version 1. The architecture records
metric and operation identity explicitly but does not add a premature generic
metric execution layer.

Pairwise analysis is enabled only by `analysis.pairwise: true`. It streams CSV
or Parquet results, evaluates every enabled target pair, preserves non-OK status
combinations, and emits summary, status, and bounded outlier tables. Analysis
failure preserves successfully verified target results and can be retried with
`hsb analyze RUN`.

Consequence analysis is retained as an internal research analysis until its
public interface is deliberately specified. Decomposition is an advanced
dataset preset plus target probe capabilities and specialized analysis using the
normal run lifecycle.

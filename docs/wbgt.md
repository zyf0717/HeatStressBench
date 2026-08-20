# WBGT analysis

WBGT is the only executable metric in run-contract version 4.0. The architecture records
metric and operation identity explicitly but does not add a premature generic
metric execution layer.

Generic pairwise analysis is enabled only by `analysis.pairwise: true`. It streams CSV
or Parquet results, evaluates every enabled target pair, preserves non-OK status
combinations independently for WBGT, Tg, and Tnwb, and emits summary, status, and
bounded outlier tables with a `component` dimension. Analysis
failure preserves successfully verified target results and can be retried with
`hsb analyze RUN`.

Comparison adapters emit the strict result header
`cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,tnwb_status,tnwb_c`.
Each `ok` status requires a finite value and every non-`ok` status requires an empty
value. Performance adapters instead emit the WBGT-only `wbgt_status,wbgt_c` suffix.

Decomposition is an advanced dataset preset whose comparison adapters emit
`results.csv` and `components.csv` in one target-container invocation. Component
validation and controller-side decomposition analysis are mandatory for those
comparison runs, independent of the generic pairwise option. Performance runs
remain WBGT-only.

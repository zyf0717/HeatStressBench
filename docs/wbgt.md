# WBGT analysis

WBGT is the only executable metric in run-contract version 4.0. The architecture records
metric and operation identity explicitly but does not add a premature generic
metric execution layer.

The three run routes intentionally produce different retained evidence and
analysis products:

```mermaid
flowchart TD
    verified["Verified execution outputs"] --> mode{"Run mode"}

    mode -- "comparison" --> comparison["Status-bound WBGT, Tg, and Tnwb rows per target"]
    comparison --> pairwiseGate{"analysis.pairwise"}
    pairwiseGate -- "true" --> pairwise["Stream every target pair and component"]
    pairwise --> pairwiseOutput["analysis/pairwise/<br/>report, summaries, status counts, and bounded outliers"]

    comparison --> decompositionGate{"decomposition-sweep"}
    decompositionGate -- "yes, mandatory" --> components["Validate target-native results.csv and components.csv"]
    components --> contributions["Attribute delta WBGT to delta Tg and delta Tnwb"]
    contributions --> mechanisms["Analyze preprocessing, forcing, kernel, solver, and pathology mechanisms"]
    mechanisms --> decompositionOutput["analysis/decomposition/<br/>hierarchical CSVs, report, and analysis manifest"]

    mode -- "performance" --> observations["Calibrated, warmup, and measured cyclic invocations"]
    observations --> performanceOutput["results/performance/<br/>observations.csv and bootstrap summary.json"]
```

Pairwise analysis streams CSV or Parquet and preserves non-OK status combinations
independently for WBGT, Tg, and Tnwb. Failure leaves verified results intact and
is retryable with `hsb analyze RUN`.

Comparison adapters emit the strict header
`cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,tnwb_status,tnwb_c`.
Each `ok` status requires a finite value and every non-`ok` status requires an empty
value. Performance adapters instead emit the WBGT-only `wbgt_status,wbgt_c` suffix.

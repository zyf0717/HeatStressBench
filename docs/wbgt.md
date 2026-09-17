# WBGT analysis

WBGT is the only executable metric in run-contract version 9.0. The architecture records
metric and operation identity explicitly but does not add a premature generic
metric execution layer.

The three run routes intentionally produce different retained evidence and
analysis products:

```mermaid
flowchart TD
    verified["Verified execution outputs"] --> purpose{"Run purpose"}

    purpose -- "comparison" --> comparison["Direct status-bound WBGT, Tg, and Tnwb rows per target"]
    comparison --> pairwiseGate{"analysis.pairwise"}
    pairwiseGate -- "true" --> pairwise["Stream every target pair and component"]
    pairwise --> pairwiseOutput["analysis/pairwise/<br/>report, summaries, status counts, and bounded outliers"]

    purpose -- "decomposition" --> components["Validate one expanded target-native evidence.csv"]
    components --> contributions["Attribute delta WBGT to delta Tg and delta Tnwb"]
    contributions --> mechanisms["Analyze preprocessing, forcing, kernel, solver, and pathology mechanisms"]
    mechanisms --> decompositionOutput["analysis/decomposition/<br/>hierarchical CSVs, report, and analysis manifest"]

    purpose -- "performance" --> observations["Calibrated, warmup, and measured cyclic invocations"]
    observations --> performanceOutput["results/performance/<br/>native and wall observations plus bootstrap summary.json"]
```

Pairwise analysis streams CSV or Parquet and preserves non-OK status combinations
independently for WBGT, Tg, and Tnwb. Failure leaves verified results intact and
is retryable with `hsb analyze RUN`.

An authoritative WBGT value is either a direct target WBGT result or an exact
target-defined component composition. A composition is authoritative only when it
uses the target's coefficients, units, guards, and operation order and is tested
for numerical identity against the direct API. This definition covers Meteor and
Thermofeel without treating a generic host-side recomposition as target output.

For component-derived WBGT, a missing or non-finite Tg or Tnwb propagates through
the target expression before status classification. `NA`/`NaN` becomes
`non-convergent`, other non-finite values become `non-finite`, and target-call
errors remain `target-error`; every non-`ok` value field is empty. Direct-result
targets classify WBGT and both components independently.

Comparison adapters emit the strict header
`cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,tnwb_status,tnwb_c`.
Each `ok` status requires a finite value and every non-`ok` status requires an empty
value. Performance adapters use a WBGT-only transport inside the unit and retain a
bounded report containing native duration, coverage, statuses, and result digest.

`ok` describes the transport status, not scientific validity. HSB preserves finite
target outputs without imposing physical plausibility bounds. Decomposition's
additional evidence fields are independently optional: blank means unavailable
or non-finite, even when the corresponding target result is `ok`. Present evidence
must be numeric and finite. Analysis tracks each diagnostic's availability
separately; unavailable evidence does not change target values or statuses.

# Runs and reproducibility

A run directory contains the exact input YAML, immutable resolved manifest,
atomic mutable state, bundled dataset evidence, target snapshots, results,
analysis, diagnostics, logs, and a terminal bundle inventory.

```text
RUN/
├── input.yaml
├── run-manifest.json
├── state.json
├── dataset/
├── targets/
├── results/
├── analysis/
├── diagnostics/
├── logs/
└── bundle-manifest.json
```

`run-manifest.json` is written once after dataset, target configuration, image,
scheduler, timeout policy, and workload identities are resolved, but before
measured execution. It contains no status. Resume reads this manifest and
retries incomplete units from `state.json`; it never reparses `input.yaml`.

Passing an existing `run-manifest.json` to `hsb run` creates a new run ID and
output directory while checking the recorded dataset, target recipe, generated
configuration, workload, and immutable image identities.

Terminal bundles classify reproduction as:

- `self-contained`: all required source bytes are bundled;
- `reacquirable`: immutable remote request/source identities permit acquisition;
- `external-source-required`: rerun needs source bytes not bundled or acquirable.

Development checkouts record Git revision and dirty state. Dirty runs retain a
binary-capable source patch and its digest under `diagnostics/`.

Pairwise analysis can be requested in YAML or added later with `hsb analyze`.
Added analysis receives an immutable supplemental manifest referencing the
original bundle; verified target results are never rewritten.

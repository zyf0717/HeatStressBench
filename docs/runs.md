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

Each successful target/shard unit atomically checkpoints content-bound verification
evidence in `state.json`. Resume trusts that evidence, skips fully verified shards,
and materializes only shards containing incomplete units. A successful terminal
resume is a read-only status response. Use `hsb verify RUN` to deliberately
re-materialize and validate every workload and result again.

Incomplete resume, manifest rerun, and new analysis require the recorded
HeatStressBench version, Git revision, source state, and dirty-patch digest to
match the executing controller. Status, audit, terminal resume, and read-only
verification reports remain available from other revisions.

Passing an existing `run-manifest.json` to `hsb run` creates a new run ID and
output directory while checking the recorded dataset, target recipe, generated
configuration, workload, and immutable image identities.

Terminal bundles make separate reproduction claims for each dependency class:

- `dataset` is `bundled`, `external-content-addressed`, or
  `external-source-required`;
- `runtime_images` is `external-content-addressed`: exact Docker image IDs are
  recorded, but image layers are not included;
- `upstream_sources` is `external-identified`: exact package, revision, and
  available digest identities are recorded, but upstream source bytes are not
  included.

There is deliberately no overall `self-contained` classification. A bundled
dataset does not imply that runtime images or upstream sources are bundled.
Global ERA5 run directories contain a lightweight content-addressed descriptor,
not the acquisition payload.

Development checkouts record Git revision and dirty state. Dirty runs retain a
binary-capable source patch and its digest under `diagnostics/`.

Pairwise analysis can be requested in YAML or added later with `hsb analyze`.
Added analysis receives an immutable supplemental manifest referencing the
original bundle; verified target results are never rewritten.

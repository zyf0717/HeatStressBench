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
Contract version `4.0` records execution scheduling policy (`maximum_workers` and
`maximum_materializers`) and each target's effective wind height; audit
concurrency is deliberately invocation-scoped.

Each successful target/shard unit atomically checkpoints content-bound verification
evidence in `state.json`. Resume trusts that evidence, skips fully verified shards,
and materializes only shards containing incomplete units. A successful terminal
resume is a read-only status response. Use `hsb verify RUN` to deliberately
re-materialize and validate every workload and result again.

For `decomposition-sweep` comparisons, each target directory contains `results.csv`,
`components.csv`, and one manifest binding both. The result rows use canonical
`wbgt_*`, `tg_*`, and `tnwb_*` status/value pairs. The controller always writes
hierarchical analysis under `analysis/decomposition`; `analysis.pairwise` controls
the three-component report under `analysis/pairwise`. Performance mode remains
WBGT-only. Terminal resume hashes the two small decomposition CSVs and reruns only
the affected target when either is missing or changed.

Incomplete resume, manifest rerun, and new analysis require the recorded
HeatStressBench version, Git revision, source state, and dirty-patch digest to
match the executing controller. Status, audit, terminal resume, and read-only
verification reports remain available from other revisions.

The automatic lifecycle is:

```text
preparing → running → finalizing → analyzing → succeeded
```

During execution, each target result is validated and its content-bound
verification evidence is checkpointed immediately. `finalizing` then checks
that every planned unit has consistent cached evidence and seals one aggregate
coverage digest. It reads O(number of units) state records and does not reread
or rehash result payloads.

`verifying` is reserved for `hsb verify RUN`, which independently rematerializes
workloads and rereads every committed result. Verification is parallel by shard:

```sh
hsb verify RUN --workers 8
```

Without `--workers`, concurrency is the smaller of the available CPU count and
the shard count. This policy is never written to `run-manifest.json`.

Input YAML and run manifests share contract version `4.0`. Readers accept the
same major through their own current minor; incompatible majors and newer unknown minors
fail closed. Version 3.x runs, numeric legacy manifests, and schema-v1 YAML have
no migration or read-only compatibility path and require their originating revision.

Passing an existing `run-manifest.json` to `hsb run` creates a new run ID and
output directory while checking the recorded dataset, target recipe, generated
configuration, workload, and immutable image identities.

Terminal bundles make separate reproduction claims for each dependency class:

- `dataset` is `bundled`, `external-content-addressed`, or
  `external-source-required`;
- `runtime_images` is `external-content-addressed`: exact Docker image IDs are
  recorded with architecture and variant, but image layers are not included;
- `upstream_sources` is `external-identified`: exact package, revision, and
  portable source digest/tree identities are recorded, but upstream source bytes are not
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

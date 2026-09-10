# Runs and reproducibility

Each run directory uses this layout:

```text
RUN/
├── input.yaml
├── run-manifest.json
├── state.sqlite
├── operational-timings.jsonl
├── dataset/
├── targets/
├── results/
├── analysis/
├── diagnostics/
├── logs/
└── bundle-manifest.json
```

Artifact authority and derivation are separate:

All runs are benchmarks. `purpose: comparison`, `purpose: decomposition`, and
`purpose: performance` distinguish the evidence and scheduling contract rather
than separating “benchmark” runs from other runs.

```mermaid
flowchart TD
    input["input.yaml<br/>exact user bytes"] --> manifest["run-manifest.json<br/>write-once resolved authority"]
    resolved["Dataset identity, target snapshots, images, schedule, and policy"] --> manifest
    manifest --> engine["Manifest-authoritative execution"]
    engine <--> state["state.sqlite<br/>transactional mutable checkpoints"]
    engine --> results["results/<br/>purpose-specific target artifacts or performance observations"]
    results --> verification["Inline verification evidence and aggregate coverage digest"]
    verification --> state
    results --> analysis["analysis/<br/>derived reports"]
    state --> analysis
    manifest --> analysis
    analysis --> inventory["bundle-manifest.json<br/>content-addressed terminal inventory"]
    results --> inventory
    manifest --> inventory
    input --> inventory
```

`run-manifest.json` is written once after dataset, target configuration, image,
scheduler, timeout policy, and shard identities are resolved, but before measured
execution. Comparison workload identities are checkpointed as shards are
materialized; performance workload identities are resolved into the manifest
before timing begins. The manifest contains no status. Resume reads it and retries
incomplete units from indexed SQLite metadata; it never reparses `input.yaml`.
Contract version `9.0` makes purpose, projection profile, adapter invocation,
wind-terrain selection, and retained artifact schema separate identities. Audit concurrency remains
invocation-scoped.

Resume checks controller-owned result manifests, immutable target identities, safe
regular-file paths, and exact recorded sizes without hashing large payloads, and
materializes only shards containing incomplete units.
Run outputs retain their producer-assigned permissions. `hsb verify RUN` forces
full workload and result rehashing and validation; use it before publication or
archival.

Comparison target directories contain one direct `results.csv` (or its Parquet
conversion) plus a controller-owned manifest. Decomposition target directories
contain one expanded `evidence.csv` plus that manifest; they do not duplicate the
comparison rows. The common prefix is the canonical `wbgt_*`, `tg_*`, and `tnwb_*`
schema. The controller always writes hierarchical decomposition analysis and can
also run pairwise analysis. Performance units bind bounded reports into state and
aggregate native-compute observations under `results/performance`.

Incomplete resume, manifest rerun, and new analysis require the recorded
HeatStressBench version, Git revision, source state, and dirty-patch digest to
match the executing controller. Status, audit, terminal resume, and non-mutating
verification reports remain available from other revisions.

The automatic lifecycle is:

```mermaid
stateDiagram-v2
    [*] --> preparing
    preparing --> running: manifest and state written
    running --> finalizing: every unit succeeds
    running --> failed: any unit fails
    finalizing --> analyzing: verification recorded and analysis requested
    finalizing --> succeeded: analysis skipped; bundle inventoried
    finalizing --> failed: verification evidence differs
    analyzing --> finalizing: requested analysis written
    analyzing --> failed: requested analysis fails
    failed --> running: resume incomplete execution
    failed --> finalizing: resume after verified execution
    succeeded --> succeeded: terminal hsb resume is non-mutating
```

`finalizing` checks cached evidence for every planned unit and records one aggregate
coverage digest in O(number of units), without rereading result payloads. Current
artifact declarations require safe relative paths, roles, SHA-256 digests, and byte
sizes, including the controller-owned result manifest. The fast cache check uses
path and size; only `hsb verify` establishes current content identity after a run.
The `artifacts` inventory is the sole per-unit artifact authority in current state;
path/hash aliases and inferred default execution fields are not accepted.

`state.sqlite` format 4 contains exact aggregate lifecycle JSON and exact canonical
per-unit JSON, with
indexed status and verification columns for resume and status. It is mutable
bookkeeping rather than scientific authority; result artifacts and their manifests
remain independently verifiable. WAL transactions make each checkpoint atomic,
while resume reconciles the unavoidable filesystem/SQLite commit boundary.
The database must already exist for every read and mutation; missing, malformed,
extended, or other-format state is rejected without creating or migrating a file.

Run, resume, and finalization JSON responses do not embed mutable unit state. Use
`hsb status RUN --json` for aggregate lifecycle fields and SQL-derived `planned`,
`pending`, `running`, `failed`, and `succeeded` unit counts.

`hsb verify RUN` is a separate audit branch:

```mermaid
flowchart LR
    recorded["Recorded lifecycle phase"] --> audit["verifying"]
    audit --> restore["Full dataset, workload, configuration, and result audit"]
    restore -- "success" --> recorded
    restore -- "failure" --> failed["failed"]
```

```sh
hsb verify RUN --workers 8
```

Audit is parallel by shard. Without `--workers`, concurrency is the smaller of
the available CPU count and shard count; it is never manifest identity.

Input YAML, run manifests, and unit records require contract version `9.0`
exactly. Every other contract version fails closed. There is no migration,
read-only fallback, or historical checkpoint reader; prior runs require their
originating revision.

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
Added analysis receives a content-addressed supplemental manifest referencing the
original bundle; verified target results are never rewritten by HeatStressBench.

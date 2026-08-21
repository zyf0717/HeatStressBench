# Architecture

The application has one execution authority under `heatstressbench.app.run`; the
domain-neutral `framework` package never imports `app`.

```mermaid
flowchart LR
    config["Configuration and catalogs"] --> resolution["Resolution"]
    resolution --> preparation["Dataset and target preparation"]
    preparation --> engine["Run engine"]
    engine --> finalization["Finalization"]
    finalization --> analysis["Analysis"]

    framework["Domain-neutral framework"] -. "imported by app" .-> resolution
    framework -. "imported by app" .-> preparation
    framework -. "imported by app" .-> engine
```

Finalization seals inline verification evidence. `hsb verify` instead rereads all
artifacts, with invocation-scoped worker policy.

## End-to-end run lifecycle

The run manifest separates mutable resolution from manifest-authoritative
execution; workload identity timing differs by mode:

```mermaid
flowchart TD
    yaml["Run YAML"]
    catalogs["Metric, preset, target, and version catalogs"]
    source["Generated, local, acquired, or external data"]

    yaml --> resolve["Parse, validate, and resolve intent"]
    catalogs --> resolve
    resolve --> dataset["Acquire or verify dataset"]
    source --> dataset
    dataset --> images["Resolve or build target images"]
    images --> configs["Generate target-effective configurations"]
    dataset --> plan["Select dates and plan bounded shards"]
    resolve --> mode{"Run mode"}

    mode -- "comparison" --> comparisonPlan["Record shard plan"]
    plan --> comparisonPlan
    mode -- "performance" --> performancePlan["Materialize combined per-target workloads"]
    plan --> performancePlan

    comparisonPlan --> identity["Write input.yaml, target snapshots, run-manifest.json, and initial state.json"]
    performancePlan --> identity
    configs --> identity

    identity --> executeMode{"Execute mode"}
    executeMode -- "comparison" --> materialize["Materialize one shard into target-specific workloads"]
    materialize --> containers["Run target containers"]
    executeMode -- "performance" --> timing["Calibrate, warm up, then run measured cyclic rounds"]
    timing --> containers

    containers --> validate["Validate output contract and bind content identity"]
    validate --> durable["Commit results or observations"]
    validate --> checkpoint["Atomically checkpoint attempt and validation evidence in state.json"]
    durable --> finalize["Finalize verification; seal comparison coverage"]
    checkpoint --> finalize

    finalize --> analyses["Run or skip mode-appropriate analysis"]
    analyses --> candidates["Write contribution candidates for verified unlisted versions"]
    candidates --> bundle["Write terminal bundle-manifest.json"]
    bundle --> succeeded["Mark state.json succeeded"]
```

Any unit failure leaves its attempt history and logs in the run. `hsb resume`
re-enters manifest-authoritative execution, rematerializes only shards containing
incomplete units, and skips units whose committed artifacts still match cached
verification evidence.

The packaged resource index exposes exactly `metrics`, `presets`, and `targets`.
Provider implementations are explicit code registrations. Target configuration
is generated at resolution time from metric, dataset semantics, and target
capabilities; no dataset-by-target configuration matrix exists.

Each target has one normal image. Host-side projection converts canonical data
to each adapter workload. Image identity depends on the target recipe, pinned
upstream, adapter, and build environment—not on the selected dataset.

Comparison and performance modes share dataset resolution, target snapshots,
image identities, `run-manifest.json`, `state.json`, verification, and bundle
inventory. Decomposition component evidence is produced in-target during comparison;
its cross-target analysis remains controller-side and uses the same checkpoints.

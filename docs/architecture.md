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

Finalization records inline verification evidence and artifact hashes. Fast resume
checks artifact paths and sizes without rereading large payloads. `hsb verify`
instead rehashes all artifacts, with invocation-scoped worker policy.

## End-to-end run lifecycle

The run manifest separates mutable resolution from manifest-authoritative
execution; workload identity timing differs by purpose:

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
    resolve --> purpose{"Run purpose"}

    purpose -- "comparison" --> comparisonPlan["Record shard plan"]
    purpose -- "decomposition" --> decompositionPlan["Record decomposition shard plan"]
    plan --> comparisonPlan
    plan --> decompositionPlan
    purpose -- "performance" --> performancePlan["Materialize combined per-profile workloads"]
    plan --> performancePlan

    comparisonPlan --> identity["Write input.yaml, target snapshots, run-manifest.json, and initial state.sqlite"]
    decompositionPlan --> identity
    performancePlan --> identity
    configs --> identity

    identity --> executePurpose{"Execute purpose"}
    executePurpose -- "comparison/decomposition" --> materialize["Materialize one shard into semantic projection profiles"]
    materialize --> containers["Run target containers"]
    executePurpose -- "performance" --> timing["Calibrate, warm up, then run measured cyclic rounds"]
    timing --> containers

    containers --> validate["Validate purpose artifact and write controller-owned manifest"]
    validate --> durable["Commit direct results, evidence, or bounded performance report"]
    validate --> checkpoint["Transactionally checkpoint attempt and validation evidence in state.sqlite"]
    durable --> finalize["Finalize verification; record row-artifact coverage"]
    checkpoint --> finalize

    finalize --> analyses["Run or skip purpose-appropriate analysis"]
    analyses --> candidates["Write contribution candidates for verified unlisted versions"]
    candidates --> bundle["Write terminal bundle-manifest.json"]
    bundle --> succeeded["Mark state.sqlite succeeded"]
```

Any unit failure leaves its attempt history and logs in the run. `hsb resume`
re-enters manifest-authoritative execution, rematerializes only shards containing
incomplete units, and skips units whose committed artifact paths and byte sizes
still match cached verification evidence. Explicit verification checks hashes.

The packaged resource index exposes exactly `metrics`, `presets`, and `targets`.
Provider implementations are explicit code registrations. Target configuration
is generated at resolution time from metric, dataset semantics, and target
capabilities; no dataset-by-target configuration matrix exists.

Each target has one normal image. Host-side projection converts canonical data
to each adapter workload. Image identity depends on the target recipe, pinned
upstream, adapter, and build environment—not on the selected dataset.

The three benchmark purposes are named for their question: comparison measures
numerical agreement, decomposition attributes implementation differences, and
performance measures native calculation time. Comparison, decomposition, and
performance share dataset resolution, target
snapshots, image identities, one execution-unit boundary, `run-manifest.json`,
`state.sqlite`, and bundle inventory. Their differences are declared by a small
purpose contract: scheduler, timing authority, adapter output, retained schema,
and intrinsic analysis. Target configuration hashes do not vary by purpose.

Workload projections are keyed by semantic profile, so targets with identical
input semantics reuse one content-addressed CSV. The explicit profile selects the image
adapter; the dispatcher does not infer execution behavior from configuration JSON.
The complete projection vocabulary is `base`, `heatstress`, `julia`, and
`kwodzicki-pywbgt`; there is no translation layer between historical and current names.
Generated target configurations use exact format version 3 for every purpose and
provider, and adapters reject any other configuration shape or version.

# Architecture

The application has one execution authority under `heatstressbench.app.run`.
Configuration and packaged catalogs resolve first; dataset and target preparation
follow; execution, verification, and analysis consume only resolved identities.
The domain-neutral `framework` package never imports `app`.

```text
config + catalogs
      ↓
resolution
      ↓
dataset + target preparation
      ↓
run engine
      ↓
finalization
      ↓
analysis
```

Finalization seals verification evidence already produced by each execution
unit. Explicit `hsb verify` is a separate audit path that rereads all artifacts;
its worker count is runtime policy rather than manifest identity.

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

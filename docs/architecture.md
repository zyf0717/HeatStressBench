# Architecture

HeatStressBench is deliberately a small application, not an extensible runtime.
Its supported interface is the `hsb` CLI and its versioned file formats. Python
imports are internal and are not a supported v1 API.

## Dependency boundary

The package has two layers:

- `heatstressbench.framework` implements domain-neutral primitives: canonical
  records, SHA-256 inventories, atomic writes, evidence closure/pinning,
  resumable workspace state, subprocess timing, and Docker command construction.
- `heatstressbench.app` implements the domain: resource lookup, data providers,
  WBGT adapters and projections, comparison workflows, reporting, and the CLI.

Dependencies point from `app` to `framework`; framework modules never import
application modules. Tests enforce this boundary.

## Runtime data flow

1. `app/resources/index.json` resolves a packaged ID to a JSON definition.
   `path:<definition.json>` bypasses the index but uses the same validators.
2. A data provider creates either a deterministic workload or a dataset bundle.
   Bundles include immutable input identities, artifact digests, row counts,
   provenance, and transformation records.
3. A target recipe prepares a Docker image from an exact upstream package
   identity or source revision plus a packaged adapter and runtime documentation.
4. The adapter reads `/input/workload.csv` and `/input/run-config.json`, then
   writes `results.csv` and `result-manifest.json` to `/output`.
5. A workflow validates complete result transport before calculating numeric,
   realistic, consequence, or performance summaries.
6. The CLI optionally copies terminal artifacts into an immutable evidence
   record and links that record to the installed application snapshot and input
   records.

Definitions are data, not executable extensions. They cannot name Python
modules or register dispatch functions. The four workflows and four provider
types are explicit mappings in application code, so accepting an arbitrary JSON
file does not enable code loading.

## Persistent state

HeatStressBench uses no database or service. Default local state is:

```text
.hsb/
  cache/                 tool caches configured by the project
  evidence/
    records/<id>/        immutable record.json plus copied artifacts
    pins/<name>.json     immutable record-closure names
  work/<run-id>/         resumable run state and intermediate artifacts
```

Run workspaces contain `state.json`, optional workflow-specific progress, and
`artifacts/result.json` after success. The evidence store copies artifacts; it
does not refer to mutable workspace files in place.

## File-format invariants

Canonical application JSON is ASCII, key-sorted, compact, newline-terminated,
and rejects floating-point values. Scientific decimal values are serialized as
decimal strings where exact representation matters. Artifact manifests use
SHA-256, safe relative paths, and closed inventories: undeclared top-level files
cause dataset verification to fail.

Result rows are ordered by `(cycle_ordinal, row_ordinal)` and identified by
`(cycle_ordinal, row_id)`. Comparison joins preserve missing and non-success
statuses rather than dropping or imputing rows.

## Deliberate exclusions

There is no study layer, task graph, repository validator, target lifecycle
state machine, runtime plugin discovery, compatibility command surface, remote
evidence service, or repository-history provenance. These exclusions keep the
scientific transformations visible and the execution boundary auditable.

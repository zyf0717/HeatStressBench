# Architecture

HeatStressBench separates declarative selection, provider-specific data work,
generic orchestration, and artifact verification.

```text
resource manifest
    -> explicit handler registry
    -> verified dataset adapter
    -> logical shard plan
    -> transient per-target CSV workloads
    -> isolated target execution
    -> adapter-selected result store
       -> CSV for one shard
       -> Parquet for multiple shards
```

## Manifest boundary

Packaged resources are indexed in `app/resources/index.json`. A reference is
either a packaged ID or `path:<json>`. Each profile and workflow definition has
an explicit `handler`; registries map that identifier to known Python functions.
There is no module-name import, entry-point discovery, or executable content in
manifests.

Manifest contracts are open-core: a handler validates the fields it consumes
and ignores unknown fields. This allows research metadata to evolve without a
format-version dispatcher. Declared artifacts remain strict about safe relative
paths, regular files, and content digests.

## Data and campaign flow

Data handlers own acquisition, bundle construction, and offline verification.
Dataset adapters own dataset identity, optional date selection, shard planning,
target workload materialization, and result-format selection.

All datasets enter one campaign engine. Generator N, local CSV, NASA POWER,
pilot ERA5, and decomposition expose one logical shard. Global/monthly ERA5
exposes bounded date/cell shards. The engine owns copied configurations,
per-shard state, bounded materialization and execution, retry, and verification.

For each shard, one materialization produces all target workloads. A worker then
runs selected targets in manifest order. State is checkpointed per
`partition/ordinal/target`, so resume retries only incomplete units. Concurrent
materialization is process-based only when the adapter declares it safe;
otherwise bounded thread pools are used.

## Result stores

The adapter declares `result_format`:

- `csv` preserves the adapter result bundle for a one-shard dataset;
- `parquet` validates adapter CSV and converts it to durable Zstandard Parquet;
- more than one planned shard with a non-Parquet store is rejected centrally.

The CSV store has no PyArrow dependency. The Parquet store imports PyArrow
lazily, so ordinary campaign use requires only Python. Analysis also uses the
optional Arrow/Pandas stack.

## Verification and audit

Verification answers whether declared executable inputs and results are safe
and internally consistent. It checks dataset identity, copied configuration
digests, path containment, result schemas, row/cycle coverage, and checkpoint
consistency. Additional manifest fields and unrelated files are ignored.

`campaign audit` compares recorded research context with the current
environment. Source revision/state, target recipe, upstream identity, and image
platform differences are warnings. They are recorded for review but are not
execution authorization. An incomplete unit still requires its recorded image
ID to be locally available because execution cannot proceed without it.

## Dependency direction

`framework` does not import `app`. Application modules depend on framework
primitives; provider adapters do not own campaign scheduling; result stores do
not own dataset logic. Optional dependency imports remain inside the features
that require them.

# Architecture

HeatStressBench is a small application, not an extensible runtime. Its supported
interface is the `hsb` CLI and its versioned file formats. Python imports are
internal and are not a supported v1 API.

## Dependency boundary

- `heatstressbench.framework` implements domain-neutral canonical JSON,
  SHA-256 identities, atomic writes, resumable state, process timing, and Docker
  command construction.
- `heatstressbench.app` implements resource lookup, providers, projections,
  target recipes, campaigns, workflows, reporting, and the CLI.

Dependencies point from `app` to `framework`; tests prohibit the reverse.
Definitions select explicit code paths and cannot register modules or plugins.
Campaign execution, Parquet transport, ERA5, and NASA POWER each occupy a
focused subpackage, and application imports use their canonical paths.

## Runtime data flow

1. `app/resources/index.json` resolves packaged IDs; `path:<definition.json>`
   uses the same validator for a local definition.
2. A provider writes a normalized dataset bundle with a manifest, digests, row
   counts, classification, and transformation metadata.
3. A target recipe prepares an image from one normalized upstream implementation
   identity, a packaged adapter, and informational runtime documentation.
4. A campaign requires a clean HeatStressBench source revision, validates the
   dataset manifest, resolves all image tags to immutable IDs and execution
   platforms, and copies configurations. Format v1 writes durable target
   workloads and source maps; format v2 materializes bounded transient shards.
5. Each adapter reads read-only `/input/workload.csv` and
   `/input/run-config.json`, then writes `results.csv` and
   `result-manifest.json` to `/output`.
6. `campaign.json` checkpoints every target transition and becomes the terminal
   manifest. Format-v1 results remain adapter CSV bundles; format-v2 adapter
   output is validated and converted to durable Parquet. Separate workflows
   consume direct paths to campaign or other result artifacts.

Generator N and local CSV use the canonical WBGT schema and the generated
configuration family. Their projection deterministically renumbers rows and
normalizes the fixed pressure/direct-fraction controls. Generator N emits exact
UTC-hour timestamps required by that configuration family. NASA POWER and ERA5
use their existing source-specific projections.

## Sharded ERA5 pipeline

The format-v2 engine is provider-neutral; the ERA5 adapter owns NetCDF access,
scientific transformation, rejection assignment, ordering, and target schemas.
For each latitude-bounded shard it copies source arrays under a narrow,
process-local NetCDF I/O lock. Monthly reads follow the files' latitude chunk
alignment, select native-order land-cell coordinates before conversion, and
avoid per-latitude decompression and full-longitude permutation. The adapter
then vectorizes transformations and fixed-decimal formatting in bounded batches
of at most 2,048 cells. Ambiguous half-even cases use the scalar Decimal oracle.
Shared Arrow string arrays are projected into four physical read-only CSVs:
legacy HeatStress, a modern file shared by HeatStressR, Liljegren C, and
thermofeel, HeatStress.jl, and pywbgt. There is no canonical tabular shard
between NetCDF and container input.

Materialization and execution use separate bounds, both defaulting to one.
ERA5 materialization uses spawned processes when its bound exceeds one;
execution workers retain shard affinity and run the six containers sequentially.
The coordinator keeps at most `materializers` in-flight or ready shards and at
most `workers` executing shards. Thus live transient workspaces are bounded by
their sum; unscheduled shards are descriptors only. Completed workloads remain
part of the materialization bound until an execution slot opens.

Each workload is closed, hashed, and made read-only before execution. A shard
workspace survives until all six targets have consumed its shared files, then
is removed. Durable state stores materialization and workload identities;
validated adapter CSV results are converted to Zstandard Parquet. Resume can
adopt identity-matching orphan results, and verification regenerates the four
workloads once per shard to validate state and result coverage. Verification is
shard-parallel only when explicitly bounded; each worker streams all six target
results against one shared materialization before cleaning its workspace.

## Persistent state

```text
.hsb/
  acquired/              raw remote acquisitions
  cache/                 project-configured tool caches
  data/                  normalized dataset bundles
  campaigns/<id>/        terminal or resumable campaign artifacts
  runs/<run-id>/         durable generic workflow state and results
  work/                  automatically cleaned transient target staging
```

Dataset, result, workflow, and campaign metadata remain beside the artifacts
they describe. There is no generic evidence database or pin namespace.

## File-format invariants

Identity-bearing application JSON is canonical: key-sorted, compact,
newline-terminated, and free of floating-point values. Scientific decimals are
strings where exact representation matters. Artifact declarations use safe
relative paths and SHA-256. Dataset and campaign verifiers reject undeclared,
missing, escaping, duplicate, or symlinked executable artifacts as applicable.

Campaign inventory is closed over every owned file except `campaign.json`
itself. Source provenance contains the package version, exact Git commit, clean
state, and resolution method without a repository path. Target recipe digests
are supplemented by normalized package-version, Git-commit, or source-file
SHA-256 identities. Image OS, architecture, and variant are executable campaign
identity; host OS, hostname, filesystem paths, and permission bits are not.

Resume trusts recorded immutable image IDs and copied inputs, preserves
successful targets, and retries pending, interrupted, or failed targets only
after confirming the stored image ID and platform remain available. It never
re-resolves a stored mutable tag.

## Deliberate exclusions

There is no general task graph, distributed scheduler, runtime plugin discovery,
compatibility command layer, remote provenance service, recipe snapshot, OCI
archive, dependency lock, publication bundle, certification state, or supported
Python API. Campaigns do not build images or automatically run pairwise
analyses. Format-v1 campaigns are serial; format-v2 concurrency is a bounded
local pipeline. Recorded image IDs are local identities, not retrieval
mechanisms or historical reconstruction guarantees.

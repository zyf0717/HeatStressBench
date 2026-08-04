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

## Runtime data flow

1. `app/resources/index.json` resolves packaged IDs; `path:<definition.json>`
   uses the same validator for a local definition.
2. A provider writes a normalized dataset bundle with a manifest, digests, row
   counts, classification, and transformation metadata.
3. A target recipe prepares an image from one normalized upstream implementation
   identity, a packaged adapter, and informational runtime documentation.
4. A campaign requires a clean HeatStressBench source revision, validates the
   dataset manifest, resolves all image tags to immutable IDs and execution
   platforms, copies configurations, and writes target workloads and source
   maps.
5. Each adapter reads read-only `/input/workload.csv` and
   `/input/run-config.json`, then writes `results.csv` and
   `result-manifest.json` to `/output`.
6. `campaign.json` checkpoints every target transition and becomes the terminal
   manifest. Separate workflows consume direct paths to campaign or other
   result artifacts.

Generator N and local CSV use the canonical WBGT schema and the generated
configuration family. Their projection deterministically renumbers rows and
normalizes the fixed pressure/direct-fraction controls. Generator N emits exact
UTC-hour timestamps required by that configuration family. NASA POWER and ERA5
use their existing source-specific projections.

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

There is no task graph, runtime plugin discovery, compatibility command layer,
remote provenance service, recipe snapshot, OCI archive, dependency lock,
publication bundle, certification state, or supported Python API. Campaigns
execute sequentially and do not build images or automatically run pairwise
analyses. Recorded image IDs are local identities, not retrieval mechanisms or
historical reconstruction guarantees.

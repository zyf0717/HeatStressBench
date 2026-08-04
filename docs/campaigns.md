# Campaigns

A campaign projects one verified dataset across all six packaged targets and
executes each target once per requested cycle count. It accepts Generator N,
local CSV, NASA POWER, and ERA5 bundles by inspecting `manifest.json`.

## Start

Supply exactly one image mapping for every packaged target:

```sh
uv run hsb campaign start .hsb/data/generator-n .hsb/campaigns/generator-n \
  --image heatstress=hsb/heatstress:generated \
  --image heatstress-r=hsb/heatstress-r:generated \
  --image heatstress-jl=hsb/heatstress-jl:generated \
  --image liljegren-c=hsb/liljegren-c:generated \
  --image thermofeel=hsb/thermofeel:generated \
  --image pywbgt=hsb/pywbgt:generated
```

Every reference is resolved to Docker's immutable `sha256:` image ID before the
exclusive output directory is created. The Docker inspection also records the
image OS, architecture, and optional variant. The campaign definition therefore
distinguishes, for example, `linux/amd64` from `linux/arm64`, regardless of the
host operating system or architecture. Targets run sequentially in fixed order;
a failure does not prevent later targets from being attempted. Any failed target
makes the command exit nonzero after the terminal failed manifest is written.

Campaign creation also requires a known, clean HeatStressBench Git revision.
CI or an exported source tree can provide equivalent metadata with
`HEATSTRESSBENCH_GIT_COMMIT` and `HEATSTRESSBENCH_SOURCE_STATE`; otherwise the
current Git checkout is inspected. Absolute repository paths are not recorded.

## Layout and manifest

```text
campaign.json
configurations/<target>.json
workloads/<target>.csv
maps/<target>.csv
results/<target>/result-manifest.json
results/<target>/results.csv
results/<target>/diagnostics.csv       # only when emitted
```

`campaign.json` records the HeatStressBench version and commit, the dataset
manifest and executable artifact identity, target recipe digests and normalized
upstream identities, requested references and resolved image IDs/platforms,
projection and configuration identities, cycles, timeout, target order,
attempts, timing and cleanup results, failures, validated result identities,
timestamps, aggregate status, and a closed file inventory. The recorded
HeatStressBench commit pins the adapters, projections, validation, campaign
logic, and analyses used by that campaign. The manifest is atomically replaced
at each state transition and is excluded from its own inventory.

Generator N and local CSV source rows are deterministically mapped to
`wbgt-row-NNNNNNNN`; pressure and direct fraction are explicitly normalized to
the generated configurations' fixed `1010 hPa` and `0.8` controls. NASA and ERA5
retain their source-specific mappings. All six maps must identify the same
ordered source rows.

## Resume and verify

```sh
uv run hsb campaign resume .hsb/campaigns/generator-n
uv run hsb campaign verify .hsb/campaigns/generator-n
```

Resume reuses copied configurations, workloads, maps, and recorded image IDs;
it never resolves the original mutable tags again. Before retrying a target, it
inspects the stored ID and requires the recorded OS, architecture, and variant.
It preserves successful targets and retries failed, pending, or interrupted
ones. Resuming a successful campaign is a verified no-op.

Resume and verify both require the currently running HeatStressBench version and
clean Git commit to match the manifest. Historical use therefore requires
checking out the recorded HeatStressBench revision and making every recorded
image ID available locally. Image IDs identify the actual local execution
environment, but do not make an image retrievable or guarantee historical
reconstruction.

Verify accepts successful and partial failed terminal campaigns. It validates
the closed inventory, target/configuration/recipe/upstream relationships,
projection digests and cross-target maps, cycles, result transport, and any
image ID emitted by an adapter. Explicit non-success result statuses are valid
campaign output and remain available to comparison workflows; process,
identity, and transport failures make the target attempt fail. Verification
does not inspect or execute Docker.

## Sharded campaigns

Campaign format version 2 is provider-neutral: a registered dataset adapter
verifies the immutable source, plans bounded shards, materializes transient
canonical rows, and projects each target workload. Source-specific partitioning
remains in the adapter; execution, checkpoint/resume, and Parquet persistence do
not depend on NetCDF or ERA5.

Prepared global ERA5 is the first registered adapter. Install the ERA5 extra and
optionally override the default one-million-row shard bound:

```sh
uv run --extra era5 hsb campaign start /shared/era5-prepared \
  .hsb/campaigns/era5-2025 --max-rows-per-shard 1000000 \
  --image heatstress=hsb/heatstress:era5 \
  --image heatstress-r=hsb/heatstress-r:era5 \
  --image heatstress-jl=hsb/heatstress-jl:era5 \
  --image liljegren-c=hsb/liljegren-c:era5 \
  --image thermofeel=hsb/thermofeel:era5 \
  --image pywbgt=hsb/pywbgt:era5
```

The bound must be at least 24; all 24 hours for one land cell remain together.
Shards are ordered by UTC day and row-major land-cell position. Normalized and
target CSV workloads are transient. Each target emits its existing CSV, which
is validated and converted with pinned PyArrow into authoritative Zstandard
Parquet:

```text
state/YYYY-MM-DD/NNNN/<target>.json
results/YYYY-MM-DD/NNNN/<target>/adapter-result-manifest.json
results/YYYY-MM-DD/NNNN/<target>/result-manifest.json
results/YYYY-MM-DD/NNNN/<target>/results.parquet
results/YYYY-MM-DD/NNNN/<target>/diagnostics.parquet  # when emitted
```

`results.parquet` contains non-null `uint32 cycle_ordinal`, UTF-8 `row_id`,
`uint32 row_ordinal`, dictionary-encoded UTF-8 `status`, and nullable `float64`
`value_c`. The source ERA5 row identity is retained across every target. Shard
states checkpoint independently, so resume retries only failed, missing, or
interrupted target/shard units.

Format-v2 verification requires the referenced dataset. If the shared dataset
has moved without changing identity, provide its new location:

```sh
uv run --extra era5 hsb campaign resume .hsb/campaigns/era5-2025 \
  --dataset /new/shared/era5-prepared
uv run --extra era5 hsb campaign verify .hsb/campaigns/era5-2025 \
  --dataset /new/shared/era5-prepared
```

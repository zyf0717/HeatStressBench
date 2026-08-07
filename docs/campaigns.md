# Campaigns

A campaign projects one verified dataset across packaged targets and executes
each selected target once per requested cycle count. It accepts Generator N,
local CSV, NASA POWER, and ERA5 bundles by inspecting `manifest.json`. Format-v1
campaigns use all six targets; format-v2 sharded campaigns may select a nonempty
subset with repeatable `--target` options.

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

For a sharded campaign, each explicit `--target` requires one matching image;
the manifest records the selected targets in canonical order. Omitting
`--target` preserves the six-target default.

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

## Format-v1 layout and manifest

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
container-ready target workloads, and records their exact identities.
Source-specific partitioning remains in the adapter; execution,
checkpoint/resume, and result Parquet persistence do not depend on NetCDF or
ERA5.

The decomposition sweep uses the normal format-v1 campaign path: its complete
8,217-row v2 workload runs once for each target, serially in canonical target
order. It does not use the shard scheduler or accept `--max-rows-per-shard`,
`--workers`, date selection, or target diagnostics.

Unless `--timeout` is provided, each target process receives 240 seconds for
every 100,000 input rows or part thereof. Sharded campaigns derive the default
from the largest planned shard; an explicit timeout remains a fixed override.

Global ERA5 can execute directly over the lightweight monthly-source dataset.
Install the ERA5 extra. The default shard bound is 1,055,544 rows:

```sh
uv run --extra era5 hsb campaign start .hsb/data/era5-global-2025 \
  .hsb/campaigns/era5-2025 \
  --materializers 2 --workers 4 --verification-workers 4 \
  --date-from 2025-01-01 --date-to 2025-12-31 \
  --image heatstress=hsb/heatstress:era5 \
  --image heatstress-r=hsb/heatstress-r:era5 \
  --image heatstress-jl=hsb/heatstress-jl:era5 \
  --image liljegren-c=hsb/liljegren-c:era5 \
  --image thermofeel=hsb/thermofeel:era5 \
  --image pywbgt=hsb/pywbgt:era5
```

`--date-from` and `--date-to` select an inclusive UTC date range and must be
provided together. The selection is recorded in the campaign and reapplied by
resume and verification; it does not rewrite or copy source NetCDF files.

The bound must be at least 24; all 24 hours for one land cell remain together.
Concurrency applies only to format-v2 sharded comparison campaigns.
Materialization and execution each default to one. `--materializers` bounds
vectorized NetCDF transformation and direct CSV serialization;
`--workers` bounds concurrently executing shard workspaces. A `1/1`
configuration still pipelines: while one shard executes, at most one later
shard may be materialized and wait for the execution slot.

Each accepted ERA5 row is written to four physical read-only workloads:

- legacy HeatStress;
- one modern workload shared by HeatStressR, Liljegren C, and thermofeel;
- HeatStress.jl with diffuse radiation;
- pywbgt with the source interval start.

Each execution worker retains shard affinity and runs all six targets
sequentially in recorded order; one target failure does not skip the remaining
targets for that shard. ERA5 uses spawned processes when `--materializers`
exceeds one, allowing transformation and CSV formatting to use multiple CPU
cores without sharing NetCDF handles. Each materializer opens its own source
view; NetCDF reads are copied under a narrow process-local I/O lock, while
transformation and serialization occur outside it.

Backpressure counts both in-flight and completed-but-waiting materializations.
At most `materializers + workers` shard workspaces can therefore exist, even
when the remaining shard plan is large. No new materialization is submitted
until a completed workload is handed to a free execution worker. Partial files
are removed on materialization failure, and the complete transient workspace is
removed after all six targets finish or execution is interrupted.

Both bounds are recorded in the campaign manifest and reused by resume.
Container durations from concurrent campaigns are operational metadata only;
they are not performance benchmark evidence. Performance runs, target checks,
and non-sharded campaigns do not use this scheduler.

HeatStress.jl diagnostics are disabled by default because their per-row artifact
is large. Pass `--diagnostics` to execute its diagnostic API and retain
`diagnostics.parquet`; the choice is recorded in the campaign execution
definition. Shards are ordered by UTC day and row-major land-cell position. No
canonical CSV or Parquet shard is written. The four target CSV workloads are
transient; adapter CSV output is validated and converted with pinned PyArrow
into authoritative Zstandard Parquet:

For monthly ERA5 sources, row-major position is evaluated after the source
`[0, 360)` longitude columns have been logically rotated into canonical
ascending `[-180, 180)` order. The same permutation is applied to the land mask
and all meteorological variables before rows are generated.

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
interrupted target/shard units. Projection state records accepted/rejected row
coverage, rejection counts, ordered row-ID digest, materialization digest, and
the executable workload digest. Verification rematerializes the four workloads
once per shard and checks these identities and durable result coverage before
removing its temporary workspace. Validation defaults to one shard at a time;
`--verification-workers` explicitly bounds concurrent shard validation for
start, resume, and verify. Each validation worker owns one temporary shard
workspace and validates its six targets serially.

Format-v2 verification requires the referenced dataset. If the shared dataset
has moved without changing identity, provide its new location:

```sh
uv run --extra era5 hsb campaign resume .hsb/campaigns/era5-2025 \
  --dataset /new/path/to/era5-global-2025 --verification-workers 4
uv run --extra era5 hsb campaign verify .hsb/campaigns/era5-2025 \
  --dataset /new/path/to/era5-global-2025 --verification-workers 4
```

## Exploratory comparative analysis

Successful format-v2 campaigns and normal format-v1 decomposition campaigns can
be streamed into all-pairs CSV summaries and a Markdown report without reopening
the source dataset:

```sh
uv run --extra analysis hsb campaign analyze .hsb/campaigns/era5-2025
```

The default output is `.hsb/analyses/<campaign-name>`, outside the campaign's
strict verified inventory. Use `--output PATH` to select another location and
`--overwrite` to replace an existing derived analysis. Each unordered target
pair is reported once; signed differences are target A minus target B. Numerical
metrics use only rows where both targets returned `ok`, while separate normalized
tables retain every status combination. The ten largest successful discrepancies
per pair are retained; no full row-level comparison is written.

For compatibility, a decomposition campaign passed to `campaign analyze`
additionally writes whole-WBGT main-effect,
two-factor interaction, status-effect, effective-input, and contrast-envelope
tables. Effects are signed target-A-minus-target-B contrasts relative to one
declared anchor. Envelopes are unweighted descriptive summaries, not global
factor-importance or correctness estimates.

For the complete hierarchical Tg/Tnwb analysis, run the target-native component
probes against the exact recorded images:

```sh
uv run --extra analysis hsb campaign analyze-decomposition \
  .hsb/campaigns/decomposition-v2
```

The default output is
`.hsb/analyses/<campaign-name>/decomposition-analysis`. It validates probe WBGT
against the authoritative campaign outputs, verifies exact
`0.2*ΔTg + 0.7*ΔTnwb` composition, analyzes Tg/Tnwb-specific declared
interactions, stratifies exact component contributions by engineering tier, and
retains identity-aware status pathologies. `--docker`, `--output`, and
`--overwrite` control the local Docker executable and derived output only;
campaign artifacts remain immutable.

The same implementation can be imported from a notebook running in any Python
environment that has HeatStressBench's `analysis` extra available:

```python
from pathlib import Path

from heatstressbench.app.campaigns.analysis import (
    analyze_campaign,
    default_analysis_output,
    write_campaign_analysis,
)

campaign = Path(".hsb/campaigns/era5-2025")
analysis = analyze_campaign(campaign)

display(analysis.frames["campaign_summary"])
display(analysis.frames["target_summary"])
display(analysis.frames["pairwise_summary"])
display(analysis.frames["pairwise_status_counts"])
display(analysis.frames["pairwise_outliers"])

write_campaign_analysis(
    analysis,
    default_analysis_output(campaign),
    overwrite=False,
)
```

Notebook servers and kernels are intentionally not project dependencies.

The hierarchical API is also notebook-importable:

```python
from heatstressbench.app.wbgt.decomposition import (
    analyze_decomposition,
    default_decomposition_output,
    write_decomposition_analysis,
)

analysis = analyze_decomposition(campaign)
write_decomposition_analysis(
    analysis,
    default_decomposition_output(campaign),
)
```

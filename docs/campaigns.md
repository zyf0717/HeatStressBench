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
exclusive output directory is created. Targets run sequentially in fixed order;
a failure does not prevent later targets from being attempted. Any failed target
makes the command exit nonzero after the terminal failed manifest is written.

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

`campaign.json` records the dataset manifest and executable artifact identity,
projection and configuration identities, requested and resolved images, cycles,
timeout, target order, attempts, timing and cleanup results, failures, validated
result identities, timestamps, aggregate status, and a closed file inventory.
It is atomically replaced at each state transition and is excluded from its own
inventory.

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

Resume reuses copied configurations, workloads, maps, and recorded image IDs.
It preserves successful targets and retries failed, pending, or interrupted
ones. Resuming a successful campaign is a verified no-op.

Verify accepts successful and partial failed terminal campaigns. It validates
the closed inventory, target/configuration/recipe relationships, projection
digests and cross-target maps, cycles, result transport, and any image ID emitted
by an adapter. Explicit non-success result statuses are valid campaign output
and remain available to comparison workflows; process, identity, and transport
failures make the target attempt fail. Verification never executes Docker.

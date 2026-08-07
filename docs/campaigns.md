# Campaigns

A campaign executes one verified dataset through a nonempty ordered target set.
Every supported dataset uses the same manifest-driven engine and durable layout.

## Lifecycle

The complete path includes dataset and image preparation before campaign
creation, then separates integrity verification from advisory environment
auditing:

```mermaid
flowchart TD
    subgraph setup[Pre-campaign setup]
        catalog["Select profile, target, and configuration manifests<br/>hsb catalog list / show"]
        doctor["Optional host readiness preflight<br/>hsb doctor --profile PROFILE"]
        remote{"Does the profile require remote data?"}
        acquire["Acquire source responses<br/>hsb data acquire"]
        build_data["Build normalized dataset bundle<br/>hsb data build"]
        verify_data["Verify dataset bundle offline<br/>hsb data verify"]
        inspect_target["Inspect target recipes and warnings<br/>hsb target inspect"]
        build_image["Build each target image<br/>hsb target build"]
        image_ids["Immutable Docker image IDs"]

        catalog --> doctor --> remote
        remote -- Yes --> acquire --> build_data
        remote -- No --> build_data
        build_data --> verify_data
        doctor --> inspect_target --> build_image --> image_ids
    end

    verify_data --> start
    image_ids --> start

    subgraph campaign[Campaign start and execution]
        start["Resolve selected images and start campaign<br/>hsb campaign start"]
        select_adapter["Dataset manifest selects an explicit adapter"]
        plan["Reverify dataset and plan logical shards"]
        shard_count{"Multi-shard adapter?"}
        csv["CSV result store"]
        parquet["Parquet result store<br/>PyArrow loaded lazily"]
        initialize["Copy configurations; record shard plan,<br/>image identities, and advisory provenance"]
        materialize["Materialize transient per-target CSV workloads"]
        execute["Execute selected targets in recorded order<br/>with bounded shard concurrency"]
        persist["Validate and persist target result"]
        checkpoint["Checkpoint partition / shard / target state"]
        remaining{"Execution units remaining?"}
        complete{"All units succeeded?"}
        succeeded["Campaign status: succeeded"]
        failed["Campaign status: failed"]

        start --> select_adapter --> plan --> shard_count
        shard_count -- No --> csv --> initialize
        shard_count -- Yes --> parquet --> initialize
        initialize --> materialize --> execute --> persist --> checkpoint --> remaining
        remaining -- Yes --> materialize
        remaining -- No --> complete
        complete -- Yes --> succeeded
        complete -- No --> failed
    end

    failed --> resume["Retry only incomplete units<br/>hsb campaign resume"]
    resume --> materialize
    succeeded --> verify["Rematerialize and verify declared integrity<br/>hsb campaign verify"]
    failed --> verify
    succeeded --> audit["Compare current provenance, recipes, and platforms<br/>hsb campaign audit"]
    failed --> audit
    succeeded --> analyze["Produce derived comparison reports<br/>hsb campaign analyze"]
```

## Start

Provide one image for each selected target. Without `--target`, all packaged
targets run in their packaged order. Repeated `--target` values define an
explicit execution order.

```sh
uv run hsb campaign start .hsb/data/generator-n .hsb/campaigns/generator-n \
  --image heatstress=hsb/heatstress:generated \
  --image heatstress-r=hsb/heatstress-r:generated \
  --image heatstress-jl=hsb/heatstress-jl:generated \
  --image liljegren-c=hsb/liljegren-c:generated \
  --image thermofeel=hsb/thermofeel:generated \
  --image pywbgt=hsb/pywbgt:generated
```

Image references resolve to immutable Docker IDs before campaign creation. The
manifest records the requested reference, resolved ID, platform, configuration
digest, target recipe digest, normalized upstream identity, dataset identity,
shard plan, scheduler limits, timestamps, and informational source provenance.
Unknown or dirty source provenance is recorded rather than rejected.

## Unified layout

```text
campaign.json
configurations/<target>.json
state/<partition>/<ordinal>/<target>.json
results/<partition>/<ordinal>/<target>/result-manifest.json
results/<partition>/<ordinal>/<target>/results.csv       # one shard
results/<partition>/<ordinal>/<target>/results.parquet   # multiple shards
dataset/...                                               # optional analysis inputs
```

Ordinary datasets use partition `all`, ordinal `0001`, and CSV. ERA5 datasets
that plan multiple shards use date partitions and Parquet. The engine enforces
the multi-shard Parquet rule; adapters cannot accidentally create a large tree
of durable CSV result shards.

Projected target workloads and row maps are transient. Verification
rematerializes them from the referenced dataset and checks their identity
against checkpoint records.

## Resume, verify, and audit

```sh
uv run hsb campaign resume .hsb/campaigns/generator-n
uv run hsb campaign verify .hsb/campaigns/generator-n
uv run hsb campaign audit .hsb/campaigns/generator-n
```

Resume preserves successful units and retries failed or interrupted units using
the recorded immutable image ID. A required image must be locally available.
Source revision, recipe, upstream, or recorded-platform drift does not block the
retry; use `campaign audit` to surface those differences.

Verify accepts successful and terminal partial campaigns. It does not inspect
Docker. It validates:

- the referenced dataset and recorded dataset identity;
- safe declared paths and copied configuration digests;
- deterministic rematerialized workload identities;
- checkpoint attempt and projection structure;
- target, configuration, image, cycle, row, status, and result digests;
- aggregate status derived from target/shard states.

Manifest extensions and unrelated files are not execution gates.

## Global ERA5

Global ERA5 needs the `era5` extra and uses Parquet because its adapter plans
multiple bounded shards.

```sh
uv run --extra era5 hsb campaign start .hsb/data/era5-global-2025 \
  .hsb/campaigns/era5-2025 \
  --date-from 2025-01-01 --date-to 2025-12-31 \
  --materializers 2 --workers 4 --verification-workers 4 \
  --image heatstress=hsb/heatstress:era5 \
  --image heatstress-r=hsb/heatstress-r:era5 \
  --image heatstress-jl=hsb/heatstress-jl:era5 \
  --image liljegren-c=hsb/liljegren-c:era5 \
  --image thermofeel=hsb/thermofeel:era5 \
  --image pywbgt=hsb/pywbgt:era5
```

`--date-from` and `--date-to` are inclusive and must be supplied together.
`--max-rows-per-shard` bounds candidate rows. `--materializers` and `--workers`
bound their respective pools; the defaults are one. `--verification-workers`
bounds rematerialization during verification. An explicit `--timeout` applies
per target unit; otherwise timeout scales by projected rows.

If the immutable source moved, rebind it without changing the manifest:

```sh
uv run --extra era5 hsb campaign verify .hsb/campaigns/era5-2025 \
  --dataset /new/path/to/era5-global-2025
```

HeatStress.jl diagnostics are off by default. `--diagnostics` retains them in
the selected result format.

## Analysis

Successful CSV or Parquet campaigns can be streamed into pairwise CSV tables
and a Markdown report:

```sh
uv run --extra analysis hsb campaign analyze .hsb/campaigns/generator-n
```

The default output is `.hsb/analyses/<campaign-name>`, outside the campaign.
Use `--output` to select a location and `--overwrite` to replace derived output.
Decomposition campaigns additionally emit factor and interaction tables from
their copied design artifacts.

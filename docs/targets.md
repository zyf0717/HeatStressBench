# Targets

The distribution packages eleven WBGT targets in alphabetical target-ID order:
Argonne C, heatmetrics, HeatStress, HeatStress.jl, HeatStressR, Kong-Huber PyWBGT,
Kwodzicki pywbgt, lwbgt, mdljts/wbgt, meteor, and thermofeel.
`hsb init` writes explicit default versions so a saved config cannot silently
follow catalogue updates.

Each target owns a `versions.yaml` replacement catalogue. An entry identifies an
exact upstream version or revision, its adapter contract, and independent sets of
datasets and purposes tested in this repository. Exact package versions absent
from the catalogue are warning-only and run optimistically. Source-revision
targets still require a listed immutable revision because a short user selector
cannot safely identify arbitrary source bytes.

The version or commit remains the support selector. Each listed entry separately
records a portable source identity: a source-distribution SHA-256 for CRAN/PyPI,
a registry Git tree for Julia, or a Git tree/blob/file identity for source targets.
Builds verify these identities before installation. Platform-specific wheels,
binaries, and image digests are deliberately excluded from the catalogue.
`hsb targets --json` emits the resolved catalogue/entry digests, adapter profile,
tested coverage, and portable source identity used to generate a software BOM.

A tested combination means that the listed upstream identity and adapter profile
has completed HeatStressBench execution and result-contract verification for both
the declared dataset route and purpose. It does not claim numerical agreement with other
targets, scientific correctness, coverage of every input/date range, portability
to every platform, or support for any unlisted pair. A dataset is either a
packaged preset ID or `csv`; its provider is derived rather than duplicated.

R registry targets resolve configured repositories in order. HeatStressR checks
CRAN current and archive sources before its r-universe repository; unlisted
versions bind the selected source URL and SHA-256 into the image build.
The fixed heatmetrics 1.0 Figshare v2 archive is acquired only from its catalogued
HTTPS URL and verified against its source SHA-256; it has no optimistic unlisted-version path.
PyPI targets resolve and verify the canonical sdist and compile it for the native
container architecture instead of selecting a platform wheel.

A successfully verified unlisted package version produces
`contribution/targets/<target>/versions.yaml`, `evidence.json`, and `issue.md` in
the run. The replacement is based on the exact catalogue digest resolved before
execution and does not edit the installed or source catalogue. The CLI supplies
an issue URL and a pull-request editor URL; submitting either is sufficient.

Each target recipe records upstream identity, acquisition policy, licensing and
redistribution constraints, adapter/build inputs, and supported WBGT operation.
Each capability record distinguishes configurable, fixed, internally derived,
and transformed scientific controls.

Resolution generates `targets/<target>.json` for the selected dataset semantics.
These snapshots explicitly preserve non-equivalent API behavior such as wind
height handling, radiation partition, solar timing, solver tolerance, pressure,
and internal derivation policies.

```mermaid
flowchart TD
    version["Exact target version or revision"] --> recipe["Recipe and verified upstream identity"]
    catalog["Optional versions.yaml coverage record"] --> recipe
    recipe --> image["One normal target image"]

    capabilities["Target capabilities"] --> resolution["Resolve target-effective behavior"]
    semantics["Dataset semantics"] --> resolution
    wind["Effective wind height and terrain"] --> resolution
    resolution --> config["Immutable target configuration snapshot"]

    shard["Verified provider shard"] --> projection["Host-side target projection"]
    resolution --> projection
    projection --> workload["Adapter workload + row identity"]

    image --> invocation["Isolated container invocation"]
    config --> invocation
    workload --> invocation
    invocation --> contract["Strict result contract"]
    contract --> evidence["Committed result + content-bound verification evidence"]
```

HeatStress, HeatStressR, and meteor accept `wind_height_m: 2` or `10` in run
YAML. For generated, CSV, decomposition, and ERA5 data, 2 m wind is projected
from canonical 10 m wind with Thermofeel's public Liljegren conversion and
earthkit-meteo solar geometry. NASA POWER uses native `WS2M`. Argonne C,
heatmetrics, HeatStress.jl, Kwodzicki pywbgt, lwbgt, and mdljts/wbgt accept `wind_terrain: urban`,
`rural`, or `auto`; omission defaults to `auto`, which requires ERA5.
Auto supplies per-row urban flags from the GURS 2020 mode on the ERA5 grid.
Explicit settings override the raster and are required for non-ERA5 runs. They
always receive 10 m wind, except that mdljts/wbgt uses its public 2 m setting for
generated, CSV, and decomposition data. NASA POWER and ERA5 use mdljts/wbgt's
native 10 m setting with the declared vertical-temperature adjustment.
Thermofeel and Kong-Huber PyWBGT keep their built-in urban treatment and always
receive 10 m wind. HeatStress, HeatStressR, and meteor use the host-side urban
conversion when 2 m is selected.

Decomposition-purpose adapters emit authoritative WBGT and component evidence
in the same container invocation; no probe image or host source mount is used.

Comparison and decomposition use the minimum target-native solver passes needed
to obtain all three retained values:

| Target | Component provenance | Native-call strategy | Authoritative WBGT |
| --- | --- | --- | --- |
| HeatStress | Public `wbgt.Liljegren` result | Exact-location batches of at most 24 rows in bounded windows | Direct result (`data`, `Tg`, `Tnwb`) |
| HeatStressR | `wbgt.Liljegren` result | One vector call per cycle | Direct result |
| HeatStress.jl | Target component result | One vector call per cycle | Direct result |
| Argonne C | Target component ABI | One native component call per row | Direct result |
| heatmetrics 1.0 | Public `heatmetrics::Tglobe`/`heatmetrics::Twb` | Bounded windows with one call to each component per row and cycle | Exact `0.1*Ta + 0.2*Tg + 0.7*Tnwb` composition |
| mdljts/wbgt 1.2 | Public `wbgt::wbgt` result | One vector call per cycle | Direct result |
| thermofeel 2.3.0 | Version-pinned `thermofeel.liljegren` component solvers | One Tg and one Tnwb solve per invocation | Exact `0.1*Ta + 0.2*Tg + 0.7*Tnwb` composition |
| Kwodzicki pywbgt | Public `pywbgt.wbgt` tuple | One vector call per invocation | Direct result |
| lwbgt 0.4.0 | Public `lwbgt.calculate_batch` result | One native serial batch call per invocation | Direct result |
| Kong-Huber PyWBGT v1.0.0 | Public `Tg_Liljegren` and `Tnwb_Liljegren` functions | One Tg and one Tnwb call per bounded exact-location or exact-timestamp partition | Exact `0.7*Tnwb + 0.2*Tg + 0.1*Ta` composition |
| meteor | Public `meteor::Tg` and `meteor::Tnwb` | One call to each component per latitude group and cycle | Exact `0.7*Tnwb + 0.2*Tg + 0.1*Ta` composition |

Argonne, lwbgt, and mdljts share a solver lineage. lwbgt 0.4.0 is an optimized
single-precision derivative qualified for exact compatibility with Argonne under
matched compiler controls; it is retained as a distinct packaged/runtime performance target,
not as independent numerical-model evidence. Argonne and mdljts do not share numerical precision: the
original uses floats and the port uses doubles, so their `0.02 C` convergence
test can stop on adjacent iterations. In a 2025 NASA POWER run, Shanghai row
`power-shanghai-2025071704` differed by `0.009384 C` in Tnwb and `0.006580 C` in
WBGT (9 versus 10 iterations); Yakutsk row `power-yakutsk-2025121012` differed by
`0.018341 C` in Tg (4 versus 3 iterations). This is target-defined numerical
divergence, not result-transport loss.

Across the same run's 102,722 mutually successful rows (Argonne minus mdljts):

| Component | Mean difference (C) | MAE (C) | RMSE (C) |
| --- | ---: | ---: | ---: |
| WBGT | 0.000000 | 0.000038 | 0.000250 |
| Tg | -0.000001 | 0.000059 | 0.000452 |
| Tnwb | 0.000001 | 0.000045 | 0.000333 |

Python comparison/decomposition calculates once per invocation and serializes the
same results for each requested cycle. Performance still executes each cycle.
R, Julia, and C component paths execute each cycle. Consolidation preserves this
existing distinction; it does not redefine what their cycle counts measure.

HeatStress comparison and decomposition call its exported `dewp2hurs`,
`calZenith`, `fTg`, and `fTnwb` functions directly and apply the package-defined
composition. Solar geometry is evaluated once per unique timestamp and latitude
in each 49,152-row window (2,048 24-hour cells when all rows are present); the
frozen target's `calZenith` accepts longitude but fixes its time offset to zero,
so longitude does not affect the result. Windowed preprocessing and immediate
serialization bound adapter working memory for million-row ERA5 shards.
Image-build equivalence checks require bit-identical component and WBGT results
against scalar `wbgt.Liljegren` calls. Performance alone retains the public
`wbgt.Liljegren` path.

Thermofeel's internal access is confined to the purpose adapter, bound to the
catalogued 2.3.0 source identity, and covered by exact equivalence tests against
`calculate_wbgt_liljegren`. Performance continues to call that public WBGT API.

Kong-Huber PyWBGT uses the exact v1.0.0 Git commit and untouched `.pyx` files.
Its catalogue-tested dataset coverage includes `generator-n`, `csv`,
`decomposition-sweep`, `nasa-power`, and `era5-global`; the ERA5-native route
has completed comparison execution and result-contract verification.
Its HSB-owned setup wrapper changes only Intel `-qopenmp` to GCC `-fopenmp` and
retains upstream `-Ofast`. The adapter derives RH with the HSB Bolton transform,
groups exact locations, calls the target's `cosza`, `coszda`, and `fdir` APIs,
applies the upstream notebook's non-positive-cosine sentinel, and passes
`is2mwind=False`. Sub-hour timestamps are passed unchanged even though the target
truncates them to integer hours. The known `-Ofast` polar-day failure remains target
behavior: HSB does not patch it, replace geometry, reject polar rows, or use a
fallback implementation. Upstream is CC BY-NC-SA 4.0; target images and derived
extensions require separate licensing review and are not approved for redistribution.

Normal runs build or reuse matching images automatically. `hsb target ...` is a
secondary diagnostic interface for inspecting recipes and isolated adapters.

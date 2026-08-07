# Target recipes

A target is an upstream WBGT implementation plus a HeatStressBench adapter,
container build environment, capability description, and run configurations.
Recipes pin the upstream implementation by commit, package version, or
source-file digest; they are runnable identities, not correctness or
qualification claims.

Campaign manifests supplement each recipe digest with one closed,
human-readable upstream identity: `package-version`, `git-commit`, or
`source-file-sha256`. A validated package or canonical repository identifier is
included as a name when the recipe already declares one. This normalized record
does not copy or snapshot the recipe.

## Packaged targets

| ID | Upstream identity | Runtime | Acquisition |
|---|---|---|---|
| `heatstress` | HeatStress after v1.0.8.1, commit `f77a263` | R | `remotes::install_github` at exact commit |
| `heatstress-r` | HeatStressR v2.2.1 | R | CRAN when exact version is present, otherwise zyf0717 r-universe |
| `heatstress-jl` | HeatStress.jl v0.3.2 | Julia ≥1.10 | Julia General registry, exact version |
| `liljegren-c` | Mirrored Liljegren C 1.1 blob at commit `cd672a8` | GNU89 C | Exact source-file SHA-256 |
| `pywbgt` | pywbgt 3.0.7 | CPython 3.10–3.12 | `pip install pywbgt==3.0.7` |
| `thermofeel` | thermofeel 2.3.0 | Python ≥3.10 | `pip install thermofeel==2.3.0` |

The Liljegren C source is a mirror whose authenticity is not independently
established. Recipe license records prohibit redistribution of prepared images;
some also prohibit source redistribution. Prepared images therefore remain
local work products.

Inspect the exact record rather than relying on this summary:

```sh
uv run hsb catalog list targets
uv run hsb catalog show targets heatstress-jl
uv run hsb target inspect heatstress-jl
```

## Recipe contents

Each recipe records:

- display name, repository ownership, citations, and public WBGT operation;
- immutable revision fields and acquisition URL/mode;
- declared and concluded license facts plus redistribution constraints;
- runtime compatibility and an informational tested-runtime record;
- configuration IDs for generated, NASA POWER, and ERA5 variants.

Sibling resources provide adapter source, Dockerfiles, informational runtime
records, capabilities, notices, and license annotations. Runtime interpreters,
base images, compilers, and transitive dependencies resolve when the image is
built; they are not target acceptance constraints. `target inspect` inventories
these files. Missing capability/runtime documents are warnings; missing
executable resources or mutable upstream identities remain errors.

## Configuration is part of the comparison

All targets expose the conceptual operation `liljegren-outdoor-wbgt-v1`, but
their public APIs do not expose identical controls. Capability files explicitly
classify controls as configurable, fixed, or equivalent. Material differences
include wind measurement height/adjustment, direct-radiation partition,
pressure handling, globe diameter, solver tolerances, solar geometry, and
worker count.

Realistic comparisons therefore derive target-specific inputs and resolve only
harmonized cohorts supported across targets. Non-sharded datasets project one
durable source workload; global ERA5 vectorizes source slices directly into four
transient target CSVs. The run result records effective control-value digests;
it does not silently claim that non-equivalent configurations are identical.

Generated configurations identify the canonical `hsb-wbgt-input-v1` schema,
not Generator N lineage. Campaigns therefore reuse the same configurations for
Generator N and mapped local CSV inputs while recording each dataset's own
manifest and row map.

Decomposition configurations use a separate target-aware schema and variant.
New campaigns use `hsb-wbgt-decomposition-sweep-v2`; the v1 configurations stay
packaged for historical inspection and validation.
Canonical pressure and direct-fraction levels are passed only where the target
accepts them as row-varying inputs. Fixed values, internal derivations, and
target transformations remain native and are recorded in decomposition output.

Decomposition mounts component probe shims into the campaign's immutable images.
The shims call target-native Tg and Tnwb kernels, reproduce target WBGT, and do
not modify production adapters. Cross-target quantities are labelled as either
target-native/replayed state or derived comparable diagnostics; reconstructed
diagnostics are never presented as direct target internals.

## Building images

Package target example:

```sh
uv run hsb target build pywbgt hsb/pywbgt:3.0.7-generated \
  --variant generated
```

Julia package target example:

```sh
uv run hsb target build heatstress-jl hsb/heatstress-jl:0.3.2-generated \
  --variant generated
```

The R, Julia, and Python targets use their ecosystem package installers.
HeatStressR, Julia General, and PyPI targets use package version as their sole
upstream acceptance pin; repository commits in package-target capability or
adapter metadata are descriptive and are not checked during preparation.
HeatStressR resolves its exact version from CRAN first and then the zyf0717
r-universe, with dependencies resolved from CRAN. Its build fails when neither
current repository index exposes the pinned version. HeatStress still uses one
exact GitHub commit through `remotes`. Liljegren C alone requires a local Git
repository through `--source`. Preparation resolves the recipe's recorded
`<commit>:<path>` to its expected Git blob, reads the blob directly from Git,
and verifies its SHA-256 before staging it. The checked-out branch, working-tree
modifications, and platform line-ending conversion are not used as source input.
Extra Docker build arguments use repeated `--build-arg NAME=VALUE` options.
Runtime selections are informational; the resolved image ID is the authoritative
identity of the built environment.

Derived NASA POWER and ERA5 variants require `BASE_IMAGE`. Preparation records
warnings when that image's target, predecessor variant, or upstream label
(package version or source revision). A derived NASA POWER image requires a
`generated` base; an ERA5 image requires a `nasa-power` base. Self-contained
variant Dockerfiles, including Liljegren C NASA POWER, do not require a base.
These compatibility findings do not gate the build. No runtime or dependency
version is checked; the resulting image ID identifies the resolved derivative.

`hsb campaign start` requires one prepared image per target and resolves every
tag before creating campaign state. Docker inspection records the immutable ID
and image OS, architecture, and optional variant; the platform comes from the
image rather than the host. Cross-architecture builds are distinct executions.
The campaign never builds or updates target images. Historical resume requires
the recorded image IDs to remain locally available, because an ID alone does not
make an image retrievable.

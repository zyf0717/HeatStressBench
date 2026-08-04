# Target recipes

A target is an upstream WBGT implementation plus a HeatStressBench adapter,
container build environment, capability description, and run configurations.
Recipes pin upstream source by commit/file digest or package artifact digest;
they are runnable identities, not correctness or qualification claims.

## Packaged targets

| ID | Upstream identity | Runtime | Acquisition |
|---|---|---|---|
| `heatstress` | HeatStress after v1.0.8.1, commit `f77a263` | R | Exact Git commit |
| `heatstress-r` | HeatStressR v2.2.0, commit `4fe741f` | R | Exact Git commit |
| `heatstress-jl` | HeatStress.jl v0.3.2, commit `2544a6d` | Julia ≥1.10 | Exact Git commit |
| `liljegren-c` | Mirrored Liljegren C 1.1 blob at commit `cd672a8` | GNU89 C | Exact source-file SHA-256 |
| `pywbgt` | pywbgt 3.0.7 | CPython 3.12, manylinux x86-64 | Exact wheel and sdist SHA-256 |
| `thermofeel` | thermofeel 2.3.0 | Python ≥3.10 | Exact wheel and sdist SHA-256 |

The Liljegren C source is a mirror whose authenticity is not independently
established. Recipe license records prohibit redistribution of prepared images;
some also prohibit source redistribution. Prepared images therefore remain
local work products.

Inspect the exact record rather than relying on this summary:

```sh
uv run hsb target list
uv run hsb target show heatstress-jl
uv run hsb target check heatstress-jl
```

## Recipe contents

Each recipe records:

- display name, repository ownership, citations, and public WBGT operation;
- immutable revision fields and acquisition URL/mode;
- declared and concluded license facts plus redistribution constraints;
- runtime compatibility and packaged dependency-resolution policy;
- configuration IDs for generated, NASA POWER, and ERA5 variants.

Sibling resources provide adapter source, Dockerfiles, exact dependency locks,
capabilities, notices, and license annotations. `target check` inventories these
files and rejects missing resources or mutable upstream identities.

## Configuration is part of the comparison

All targets expose the conceptual operation `liljegren-outdoor-wbgt-v1`, but
their public APIs do not expose identical controls. Capability files explicitly
classify controls as configurable, fixed, or equivalent. Material differences
include wind measurement height/adjustment, direct-radiation partition,
pressure handling, globe diameter, solver tolerances, solar geometry, and
worker count.

Realistic comparisons therefore project one source workload into target-specific
inputs and resolve only harmonized cohorts supported across targets. The run
result records effective control-value digests; it does not silently claim that
non-equivalent configurations are identical.

## Building images

Package target example:

```sh
uv run hsb target prepare pywbgt \
  --variant generated \
  --image hsb/pywbgt:3.0.7-generated
```

Git-source target example:

```sh
git clone https://github.com/zyf0717/HeatStress.jl.git .hsb/sources/HeatStress.jl
git -C .hsb/sources/HeatStress.jl checkout 2544a6d620b5283a912f008bd951f1952a54a4c5
uv run hsb target prepare heatstress-jl \
  --source .hsb/sources/HeatStress.jl \
  --variant generated \
  --image hsb/heatstress-jl:0.3.2-generated
```

The builder copies only packaged environment/adapter resources and the verified
source into a temporary context, builds the selected Dockerfile, removes the
context, and returns the resolved image ID. Extra Docker build arguments must
use repeated `--build-arg NAME=VALUE` options. Their values are not captured in
the current preparation record, so avoid them when the resulting image must be
reproduced from evidence alone.

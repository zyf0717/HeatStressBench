# Development

HeatStressBench supports CPython 3.11 or newer and recommends Python 3.12 for
development. The project uses uv for locked environments and Hatchling for
distributions.

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build
```

## Git workflow

Name branches with the same change-type prefixes used by commit subjects:
`feat/`, `fix/`, `docs/`, `refactor/`, `test/`, `perf/`, `build/`, `ci/`, or
`chore/`. Follow the prefix with a short kebab-case description, for example
`feat/decomposition-diagnostics`, `fix/run-validation`, or
`docs/branch-naming`.

Use `<type>[(scope)]: <summary>` for commit subjects. A branch prefix describes
the branch's primary intent; supporting commits may use a different type when
that more accurately describes the individual change.

## Windows

Use Docker Desktop with the WSL 2 backend and Linux containers for target builds
and runs. Its initial installation requires Windows elevation. Start Docker
Desktop and open a new terminal after installation so that `docker` is available
on `PATH`; verify the backend with `docker info` before preparing targets.

The global ERA5 downloader uses a non-blocking OS-native file lock, including
`msvcrt` byte-range locking on Windows, to reject concurrent writers to one
acquisition directory. General CLI startup lazily imports global ERA5 support.
Native Windows target checks currently leave their read-only staging files under
`.hsb/work`; WSL 2 remains the clean execution path until cleanup clears Windows
file attributes before removing those workspaces. Native test runs also require
an LF-preserving checkout (`core.autocrlf=false`) for byte-canonical JSON and
Windows Developer Mode or elevation for symlink-security tests.

Run one focused module while developing:

```sh
uv run pytest tests/test_comparison.py
uv run pytest tests/test_runs.py
uv run --extra era5 pytest tests/test_sharded_runs.py
uv run --extra era5 pytest tests/test_era5_sharded_runs.py
```

The standard checks are offline and do not build or execute evaluated targets.
Raw acquisitions, normalized data, runs, transient work, and target
installations belong under ignored `.hsb/` storage or the local container
engine, never the trusted development environment.

## Derived run analyses

The normal pairwise lifecycle generates overall and decomposition-scenario tables,
including `scenario-pairwise-summary.csv`, under `RUN/analysis/pairwise`. Add or
retry that analysis with:

```sh
uv run --extra analysis hsb analyze .hsb/runs/wbgt-comparison-example
```

Target-native `Tg`, `Tnwb`, and precursor extraction is a distinct developer
diagnostic. Invoke its package API against a successfully verified decomposition
run; its default output is outside the immutable run directory:

```python
from pathlib import Path

from heatstressbench.app.wbgt.decomposition import (
    analyze_decomposition,
    default_decomposition_output,
    write_decomposition_analysis,
)

run = Path(".hsb/runs/wbgt-comparison-example")
write_decomposition_analysis(analyze_decomposition(run), default_decomposition_output(run))
```

The precursor analysis includes only quantities with comparable semantics
across all targets: effective pressure, humidity and vapour pressure, solar
geometry and partitioning, effective wind, atmospheric emissivity, sensor
radiative forcing, and wet-bulb vapour-pressure pole diagnostics. It excludes
iteration counts and transport-property subterms whose definitions or
evaluation temperatures differ across implementations.

Benchmark one production ERA5 shard independently of container execution. Use
the same `--max-rows-per-shard` and filesystem that the run uses; dataset
verification is timed and reported separately:

```sh
uv run --extra era5 python scripts/benchmark_era5_materialization.py \
  .hsb/data/era5-global \
  --work-root .hsb/benchmarks \
  --max-rows-per-shard 1000000 \
  --shard-id 2025-01-01-0001 \
  --repetitions 3
```

The JSON result records the exact source revision, platform, work-root path,
shard definition, accepted/rejected rows, four physical workload identities,
bytes, per-run throughput, and duration summary. Machine-readable timing events
are also emitted to standard error as each major step completes. Materialization
is divided into source reads, invariant preparation, vector transforms, numeric
formatting, Arrow projection assembly, CSV writes, close/flush, coverage
validation, hashing/chmod, and identity finalization. Workspace creation, result
inspection, cleanup, dataset verification, shard planning, and metadata
collection are reported separately.

Keep `heatstressbench.framework` independent of `heatstressbench.app`. Add
scientific behavior directly to the application at its lowest cohesive module;
avoid plugin discovery, task graphs, repository-state dependencies, and
compatibility layers.

Resource definitions under `src/heatstressbench/app/resources` ship in wheels.
When changing one, update the index or closed validator that owns it and run the
resource/structure tests. See [implementation notes](docs/development.md) for
format and adapter invariants.

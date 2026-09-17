# Contributing

HeatStressBench supports CPython 3.11 through 3.14 and recommends Python 3.12 for
development. The project uses uv for locked environments and Hatchling for
distributions.

## Development setup

Create the locked development environment with all optional dependencies:

```sh
uv sync --locked --all-extras --dev
```

Keep generated datasets, acquisitions, runs, transient work, benchmarks, and
target installations under ignored `.hsb/` storage or the local container engine.
Do not commit credentials, local configuration, benchmark outputs, or generated
target artifacts.

For security vulnerabilities, follow [SECURITY.md](SECURITY.md) instead of opening
a public issue.

## Branch names

Use a short kebab-case branch name with one of these standard change-type prefixes:

- `feat/` for user-visible functionality;
- `fix/` for defects;
- `docs/` for documentation-only changes;
- `refactor/` for behavior-preserving restructuring;
- `test/` for test-only changes;
- `perf/` for performance improvements;
- `build/` for packaging or dependency work;
- `ci/` for automation changes;
- `chore/` for repository maintenance.

Examples: `feat/decomposition-diagnostics`, `fix/run-validation`, and
`docs/contribution-workflow`. Keep one primary concern per branch.

## Conventional Commits

Commit subjects must follow [Conventional Commits](https://www.conventionalcommits.org/):

```text
<type>[(scope)]: <imperative summary>
```

Use the branch types above as commit types. The branch prefix describes the
branch's primary intent; supporting commits may use a different type when that
more accurately describes the individual change. Use `!` or a `BREAKING CHANGE:`
footer for incompatible changes. Keep commits reviewable, self-contained, and
free of unrelated formatting or generated-file churn.

Examples:

```text
fix(adapter): preserve row status after batch failure
docs: document target qualification workflow
feat(cli)!: require explicit dataset selection
```

## Ruff and code quality

Run Ruff from the repository root. Apply formatting before checking it:

```sh
uv run ruff format .
uv run ruff check --fix .
uv run ruff check .
uv run ruff format --check .
```

Review automatic fixes before committing. Do not suppress a lint rule without a
specific correctness or compatibility reason. Preserve the configured Python 3.11
language floor and 100-column line length.

## Tests and packaging

Add focused regression coverage for behavior changes, including boundary and
failure cases. Run the full local quality gate before opening or updating a pull
request:

```sh
uv lock --check
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build
uvx --from twine==7.0.0 twine check dist/*
```

Run one focused module while developing:

```sh
uv run pytest tests/test_comparison.py
uv run pytest tests/test_runs.py
uv run --extra era5 pytest tests/test_sharded_runs.py
uv run --extra era5 pytest tests/test_era5_sharded_runs.py
```

The standard tests are offline and do not build or execute evaluated targets. CI
runs the suite on Python 3.11 through 3.14, with Python 3.12 coverage on Linux,
macOS, and Windows. Dependency changes must update `uv.lock`; unrelated changes
must leave it untouched.

## Pull requests

Before requesting review:

1. Rebase or merge the current default branch and resolve conflicts locally.
2. Keep the diff scoped and remove debugging code and generated artifacts.
3. Describe the problem, implementation, correctness risks, and verification.
4. Call out scientific, compatibility, performance, provenance, or operational
   effects explicitly.
5. Update user, architecture, target, or run documentation when behavior changes.
6. Confirm all required CI checks pass.

Do not mix a broad refactor with a scientific or behavioral change unless the
separation would make correctness harder to verify.

## Architecture and implementation constraints

Keep dependency direction from configuration/catalogues toward resolution,
preparation, execution, verification, and analysis. `heatstressbench.framework`
must remain domain-neutral and cannot import `heatstressbench.app`. Add scientific
behavior directly to the application at its lowest cohesive module; avoid plugin
discovery, task graphs, repository-state dependencies, and compatibility layers.

New providers require explicit registration. New target behavior belongs in
target capabilities and generated effective configuration. Do not add parallel
orchestration, another checkpoint file, dataset-specific normal images, or a
static dataset-by-target configuration matrix.

Large textual results must use deterministic bounded serialization without an
optional high-performance dependency. Tests must cover chunk boundaries, multiple
cycles, numeric precision, statuses, and row order. Solver invocation counts and
result bytes must remain invariant across transport-only refactors.

Run-output integrity must not depend on POSIX ownership or read-only mode bits.
Every current result artifact records a safe relative path, role, SHA-256, and byte
size. Resume remains a bounded metadata check; tests for integrity-sensitive
changes must use the full `hsb verify` path.

Current adapters must emit `adapter-report.json` with `target_id` and the exact
image identity. Do not add manifest-name fallbacks, aggregate target-configuration
fallbacks, or runtime defaults for fields resolved into the run manifest.

Resource definitions under `src/heatstressbench/app/resources` ship in wheels.
When changing one, update the index or closed validator that owns it and run the
resource and structure tests. See the [implementation notes](docs/development.md)
for format and adapter invariants.

## Target source and image policy

`versions.yaml` is the only authoritative target catalogue. An exact version or
commit is the support selector. Every listed entry also records a portable source
identity: a registry source-distribution SHA-256, a Git tree, or the existing
single-file Git/blob identity. Builds verify that identity before installing the
target. PyPI targets build from the verified sdist rather than a wheel.

Do not add platform wheel hashes, binary hashes, or container-manifest digests to
the catalogue. Target Dockerfiles use explicit semantic multi-architecture base
tags; each run records the actual image ID, architecture, and variant it executed.
This keeps source identity portable while retaining platform-specific execution
evidence.

When updating a target:

1. Resolve the exact source artifact from its canonical registry or repository.
2. Record its portable hash/tree identity and adapter profile in `versions.yaml`.
3. Verify the source inside the image build before installation.
4. Run catalogue/provenance tests and all nine-target Generator-N and
   decomposition qualification on each claimed architecture.
5. Generate `hsb targets --json` for release evidence; never maintain a second
   target lockfile manually.

Purpose adapters must not repeat a native solver pass when the target's returned
components define WBGT exactly. Any component-derived WBGT requires equivalence
tests against the target's direct API across representative, boundary, and failure
inputs, including status propagation. Internal target APIs require an immutable
version pin, the narrowest practical import surface, and explicit recipe and
capability provenance.

See [RELEASING.md](RELEASING.md) for release-candidate and go-live gates.

## Windows

Use Docker Desktop with the WSL 2 backend and Linux containers for target builds
and runs. Its initial installation requires Windows elevation. Start Docker
Desktop and open a new terminal after installation so that `docker` is available
on `PATH`; verify the backend with `docker info` before preparing targets.

Use an LF-preserving checkout (`core.autocrlf=false`) for byte-canonical JSON;
temporary target-source repositories configure their own LF-preserving checkout.
Windows Developer Mode or elevation is needed for symlink-security tests.

Shell-dispatch tests need Git for Windows' POSIX tools on `PATH`. For the standard
Git installation, the tested PowerShell setup is:

```powershell
$env:Path = "$env:ProgramFiles\Git\usr\bin;$env:Path"
$testRoot = Join-Path $env:USERPROFILE ('hsb-qa-' + [guid]::NewGuid().ToString('N').Substring(0,6))
uv run pytest --basetemp $testRoot
```

The short pytest directory avoids Windows path-length failures. Host-native
runtime tests may skip when tools are absent; use the separate
[Docker qualification](RELEASING.md) to cover all target runtimes.

## Derived run analyses

The normal pairwise lifecycle generates overall and decomposition-scenario tables,
including `scenario-pairwise-summary.csv`, under `RUN/analysis/pairwise`. Add or
retry that analysis with:

```sh
uv run --extra analysis hsb analyze .hsb/runs/wbgt-comparison-example
```

Decomposition targets emit one expanded `evidence.csv` in each container
execution. Component validation and hierarchical analysis are intrinsic to the run
and are written atomically under `RUN/analysis/decomposition`. `hsb analyze RUN`
regenerates controller-side analysis without rerunning targets.

The precursor analysis includes only quantities with comparable semantics across
all targets: effective pressure, humidity and vapour pressure, solar geometry and
partitioning, effective wind, atmospheric emissivity, sensor radiative forcing,
and wet-bulb vapour-pressure pole diagnostics. It excludes iteration counts and
transport-property subterms whose definitions or evaluation temperatures differ
across implementations.

Benchmark one production ERA5 shard independently of container execution. Use the
same `--max-rows-per-shard` and filesystem that the run uses; dataset verification
is timed and reported separately:

```sh
uv run --extra era5 python scripts/benchmark_era5_materialization.py \
  .hsb/data/era5-global \
  --work-root .hsb/benchmarks \
  --max-rows-per-shard 1000000 \
  --shard-id 2025-01-01-0001 \
  --repetitions 3
```

The JSON result records the exact source revision, platform, work-root path, shard
definition, accepted/rejected rows, four physical workload identities, bytes,
per-run throughput, and duration summary. Machine-readable timing events are also
emitted to standard error as each major step completes. Materialization is divided
into source reads, invariant preparation, vector transforms, numeric formatting,
Arrow projection assembly, CSV writes, close/flush, coverage validation,
hashing/chmod, and identity finalization. Workspace creation, result inspection,
cleanup, dataset verification, shard planning, and metadata collection are
reported separately.

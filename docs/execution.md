# Execution

HeatStressBench keeps target software outside its own Python environment.
Docker image construction may fetch dependencies; evaluated execution is
offline and receives only declared inputs.

## Target lifecycle

`target show` returns the packaged recipe and its digest. `target check` without
execution arguments performs a static resource check: required adapter,
environment, capability, acquisition, and immutable revision fields must exist.

```sh
uv run hsb target show thermofeel
uv run hsb target check thermofeel
```

`target prepare` builds one of three adapter variants:

- `generated`: canonical Generator N input;
- `nasa-power`: point realistic-input projection;
- `era5`: gridded realistic-input projection.

```sh
uv run hsb target prepare thermofeel \
  --variant generated \
  --image hsb/thermofeel:generated
```

The R, Julia, and Python targets reject `--source` and install their exact
upstream identity through `remotes`, Julia `Pkg`, or `pip`. Liljegren C requires
a local checkout via `--source` because no package distribution exists. Runtime
and transitive dependencies resolve during the build. The image name is a local
tag; the command returns Docker's resolved image ID for later use.

Derived NASA POWER and ERA5 builds require `--build-arg BASE_IMAGE=...`. The base
must carry the recipe's single upstream implementation label: package version
for registry targets or source revision for GitHub/file targets. Runtime versions
are not constrained. The resulting derivative is identified by its image ID.

## Isolated invocation

An execution check requires all three execution arguments:

```sh
uv run hsb target check thermofeel \
  --image hsb/thermofeel:generated \
  --workload .hsb/data/generator-n/workload.csv \
  --configuration generated-thermofeel \
  --cycles 1 \
  --timeout 300
```

The workload must already be projected into the selected target's input schema.
`target check` executes only that target and workload; it is not a multi-target
campaign runner. A supplied image tag is resolved to its immutable `sha256:` ID
before execution. The workload and configuration are copied to mode-`0444`
staging files before being mounted.

The generated Docker invocation uses:

- `--network=none`, a read-only root filesystem, and all capabilities dropped;
- `no-new-privileges` and an isolated `noexec,nosuid,nodev` `/tmp`;
- read-only mounts for `/input/workload.csv` and `/input/run-config.json`;
- one writable `/output` mount;
- `HOME=/tmp`, `LANG=C.UTF-8`, and `TZ=UTC`;
- no credential, repository, Docker socket, or evidence-store mount.

Timeouts force-remove the named container and retain both execution and cleanup
return codes. Performance runs may additionally pin a CPU using
`--cpuset-cpus` from the performance plan.

## Adapter contract

Each image receives four positional arguments: workload path, output directory,
cycle count, and configuration path. It must write:

- `results.csv` with columns `cycle_ordinal,row_id,row_ordinal,status,value_c`;
- `result-manifest.json` containing target identity, cycle and row counts, and
  the SHA-256 digest of `results.csv`.

Successful values must be finite. Non-success rows carry an explicit status and
an empty value. Supported statuses include invalid/missing input,
non-convergence, bracket/residual/iteration failures, target error, timeout,
unsupported input, and non-finite output. Rows must remain ordered; duplicate or
reordered identities fail transport validation.

The stronger execution check and performance workflow require every expected
row to have status `ok`. Numeric comparison accepts explicit non-success and
unmatched rows so coverage defects remain part of the result.

## Run state and failure handling

`hsb run start` writes `state.json` before executing. A successful workflow
writes `artifacts/result.json`; a caught failure marks the workspace terminal
and records the failure string. `run resume` only re-enters a nonterminal
workspace, using the original absolute input paths. Performance progress is
checkpointed per calibration, warm-up, and measured invocation, allowing an
interrupted performance workspace to reuse completed observations.

Failed terminal runs cannot produce Markdown reports. If evidence is enabled,
both successful and failed terminal operations produce evidence records;
interruption before the CLI reaches a terminal handler may leave only the
workspace for explicit resume.

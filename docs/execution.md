# Execution

HeatStressBench keeps target software outside its Python environment. Image
construction may fetch dependencies; evaluated execution is offline and
receives only declared inputs.

## Target lifecycle

`target show` returns a packaged recipe and digest. `target check` without
execution arguments performs a static resource check.

```sh
uv run hsb target show thermofeel
uv run hsb target check thermofeel
uv run hsb target prepare thermofeel \
  --variant generated \
  --image hsb/thermofeel:generated
```

Preparation supports `generated`, `nasa-power`, and `era5` variants. R, Julia,
and Python targets install the recipe's single upstream identity through their
ecosystem installer. Liljegren C verifies one source blob from a local checkout.
Runtime and transitive dependency versions are informational. Preparation
returns the resolved image ID.

NASA POWER and ERA5 variants derive from a prepared base image supplied through
`--build-arg BASE_IMAGE=...`; the derived image ID is its executable identity.

## Isolated invocation

```sh
uv run hsb target check thermofeel \
  --image hsb/thermofeel:generated \
  --workload .hsb/data/generator-n/workload.csv \
  --configuration generated-thermofeel \
  --cycles 1 \
  --timeout 300
```

The workload must already match the target input schema. `target check` executes
only that target. Use `campaign start` for manifest-backed projection or sharded
materialization and execution across all six targets.

Before execution, image tags are resolved to immutable IDs and input files are
copied to mode-`0444` staging paths under `--work-root` (default `.hsb/work`).
Target checks remove that staging directory after success or failure.
Docker receives:

- no network, a read-only root filesystem, dropped capabilities, and
  `no-new-privileges`;
- an isolated `noexec,nosuid,nodev` `/tmp`;
- read-only workload and configuration mounts plus one writable output mount;
- `HOME=/tmp`, `LANG=C.UTF-8`, `TZ=UTC`, and the resolved image ID;
- no credentials, repository, Docker socket, acquisition, data, or campaign
  root mount.

Timeout cleanup force-removes the named container and records both execution and
cleanup return codes.

## Adapter contract

Each image receives workload path, output directory, cycle count, and
configuration path. It writes `results.csv` with
`cycle_ordinal,row_id,row_ordinal,status,value_c` and a
`result-manifest.json` declaring target, cycles, result rows, configuration
digest, and results digest. Realistic adapters also declare the image ID.

Successful values must be finite. Non-success rows carry explicit statuses and
empty values. Rows remain ordered; duplicate, missing, or reordered identities
fail transport validation. Target execution checks and performance runs require
all expected rows to be `ok`. Campaigns preserve valid non-success statuses so
later comparisons expose target coverage differences.

## Resumable state

Generic workflows checkpoint `state.json` under `.hsb/runs` or an explicit
`--workspace` and write `artifacts/result.json` on success. These workspaces are
durable because performance runs resume from them and reports consume them.
Performance checkpoints completed calibration, warm-up, and measurement
invocations.

Campaigns use artifact-local `campaign.json` instead. They checkpoint every
attempt, attempt all six targets despite individual failures, and retain a
verifiable partial terminal manifest. See [Campaigns](campaigns.md).

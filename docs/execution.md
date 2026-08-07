# Execution

HeatStressBench keeps target software outside its Python environment. Image
construction may fetch dependencies; evaluated execution is offline and
receives only declared inputs.

## Readiness preflight

`doctor` is a fast, read-only host check. Without a profile, unavailable Docker
is advisory and unused optional dependencies are skipped. Selecting a profile
makes Docker required and checks only dependencies needed by that profile; ERA5
profiles therefore require the `era5` extra, while ordinary CSV workloads do
not require PyArrow.

```sh
uv run hsb doctor
uv run --extra era5 hsb doctor --profile era5-global-2025
```

The command does not contact services, validate credentials, pull images,
create the work root, or inspect datasets. Use `data verify` for dataset
integrity, `campaign verify` for campaign artifacts, and `campaign audit` for
advisory provenance and platform drift.

## Target lifecycle

`target inspect` returns a packaged recipe, digest, and advisory resource
warnings. `target build` prepares an image.

```sh
uv run hsb target inspect thermofeel
uv run hsb target build thermofeel hsb/thermofeel:generated \
  --variant generated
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
uv run hsb target run thermofeel hsb/thermofeel:generated \
  .hsb/data/generator-n/workload.csv generated-thermofeel \
  --cycles 1 \
  --timeout 300
```

The workload must already match the target input schema. `target run` executes
only that target. Use `campaign start` for manifest-backed projection or sharded
materialization and execution across all six targets.

Before execution, image tags are resolved to immutable IDs and input files are
copied to mode-`0444` staging paths under `--work-root` (default `.hsb/work`).
Target runs remove that staging directory after success or failure.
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

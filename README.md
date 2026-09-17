# HeatStressBench

HeatStressBench is a local application for executing and comparing nine outdoor
Wet Bulb Globe Temperature (WBGT) implementations. It resolves data, target
versions, target-effective scientific controls, images, execution, verification,
and optional pairwise analysis from one strict YAML file.

It does not certify implementations, define a normative WBGT equation, or imply
that agreement establishes correctness.

## Installation

HeatStressBench supports CPython 3.11 through 3.14. Target execution also requires
a running Docker daemon using Linux containers. Releases are distributed through
[GitHub Releases](https://github.com/zyf0717/HeatStressBench/releases), not PyPI.
Download the release wheel, then install the comparison and analysis capabilities:

```sh
uv tool install "./heatstressbench-1.0.0-py3-none-any.whl[analysis]"
```

NASA POWER comparison output additionally requires the `parquet` extra; ERA5
requires the `era5` extra.

## Setup from a clone

Install Git and [uv](https://docs.astral.sh/uv/getting-started/installation/).
For target execution, install and start Docker for your host:

- Linux: Docker Engine, accessible from your current user account.
- macOS: Docker Desktop for your Mac's processor architecture.
- Windows 11: Docker Desktop with the WSL 2 backend and Linux containers.

Open a new terminal after installation. The following commands work in Bash/Zsh
on Linux/macOS and PowerShell on Windows:

```sh
git clone --config core.autocrlf=false https://github.com/zyf0717/HeatStressBench.git
cd HeatStressBench

uv python install 3.12
uv sync --python 3.12 --locked --all-extras --dev

git rev-parse HEAD
uv run hsb --version
uv run pytest
docker info --format '{{.OSType}}/{{.Architecture}}'
```

The clone setting preserves LF line endings, including on Windows. Python 3.12
and all controller extras are installed through uv; no environment activation is
needed. These checks do not build target images. See
[CONTRIBUTING.md](CONTRIBUTING.md#windows) for Windows symlink-test permissions.

For candidate testing, check out the required branch or commit after cloning and
before syncing the environment; use the same clean commit on every host. See
[RELEASING.md](RELEASING.md) for the full qualification procedure.

The examples below use `uv run hsb` from the checkout. With the installed release
wheel, use `hsb` instead.

Current target-execution evidence covers Linux x86-64, Windows 11 x86-64 with
Docker Desktop's WSL 2 backend, and macOS Apple Silicon:

| Host | Target container | Qualification |
|---|---|---|
| Linux x86-64 | `linux/amd64` | Nine-target integration qualified; final release gate required |
| Windows 11 x86-64 with Docker Desktop (WSL 2) | `linux/amd64` | Controller CI and native nine-target comparison end-to-end tested; final release gate required |
| macOS Apple Silicon | `linux/arm64/v8` | Controller CI and native nine-target comparison end-to-end tested; final release gate required |

Numerical identity is required for deterministic reruns on the same platform,
not between CPU architectures.
The Windows run used Windows 11 Pro build `26200.9457`, WSL `2.7.14.0`, and
Docker Desktop `4.91.0`; all nine targets completed the 2025 NASA POWER comparison,
verification, and pairwise analysis.
See [RELEASING.md](RELEASING.md) for the cross-host qualification procedure.

## Quick start

```sh
uv run hsb init
uv run hsb validate .hsb/configs/run.yaml
uv run hsb doctor .hsb/configs/run.yaml
```

In a terminal, `hsb init` first asks where to write the configuration (default
`.hsb/configs/run.yaml`), guides you through purpose, dataset, and any required
source or date fields, then asks for the run output root (default `.hsb/runs`). It
generates provider-valid wind-terrain controls, all nine default target versions,
WBGT, and compatible analysis settings. For unattended use, provide the selections
explicitly; omitted config and output paths retain those defaults:

```sh
uv run hsb init --dataset generator-n --purpose comparison
```

See [Configuration](docs/configuration.md#initialization) for CSV, NASA POWER,
ERA5, decomposition, and performance examples. Edit `targets` and
`run.output_root` as needed; set a target's `enabled` field to `false` to exclude it.

The first run acquires sources and builds missing Docker images for every enabled
target, including Kong-Huber in the default configuration. This requires network
access and can take substantial time and disk space. Matching existing images
are reused; no separate image-build command is needed. For remote datasets, the
CLI announces the acquisition date range and destination before provider requests
begin, followed by provider submission and download events. Image preparation
reports each target as `cached`, `building`, then `ready`; successful raw Docker
build logs are suppressed, while failures include the final diagnostic lines:

```sh
uv run hsb run .hsb/configs/run.yaml
```

Paths supplied to `hsb init` are interpreted from the directory where the command
is invoked, then stored relative to the generated YAML. Thus the default file
`.hsb/configs/run.yaml` contains `output_root: "../runs"`, which runtime resolution
maps to project-level `.hsb/runs`. Each execution creates a unique,
non-overwritten child below that root using local time
(`wbgt-comparison-YYYYMMDD-HHMMSS`) and prints its exact path. A same-second
collision receives `-1`, then `-2`; existing runs are never reused or overwritten.

Inspect or continue a run with:

```sh
uv run hsb status .hsb/runs/wbgt-comparison-20250809-120000
uv run hsb resume .hsb/runs/wbgt-comparison-20250809-120000
uv run hsb verify .hsb/runs/wbgt-comparison-20250809-120000 --workers 8
uv run hsb analyze .hsb/runs/wbgt-comparison-20250809-120000
```

Use `--json` on primary commands for structured automation output.

## Documentation

- [Configuration](docs/configuration.md): purposes, target selection, wind controls, and result storage.
- [Data](docs/data.md): generated inputs, local CSV, NASA POWER, ERA5, and acquisition.
- [Runs and reproducibility](docs/runs.md): manifests, resume, verification, and retained evidence.
- [Targets](docs/targets.md) and [WBGT analysis](docs/wbgt.md): target behavior and result interpretation.
- [Architecture](docs/architecture.md) and [Execution](docs/execution.md): implementation and diagnostics.
- [Contributing](CONTRIBUTING.md) and [Releasing](RELEASING.md): development and cross-OS qualification.

The stable v1 public surface is the documented `hsb` CLI, schema-9.0 YAML, and
documented run/result artifacts. Modules below `heatstressbench.app` and
`heatstressbench.framework` are internal and may change without compatibility
guarantees.

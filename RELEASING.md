# Releasing HeatStressBench

Releases are published on GitHub, with optional Zenodo archival. There is no PyPI
publication step. The tag-triggered workflow builds and attests the wheel, sdist,
target catalogue, release notes, and checksums, then prepares a **draft** GitHub
release. Publication is a separate review action.

## Qualification scope

Linux x86-64 with native `linux/amd64` Docker containers is the initial qualified
target platform. macOS Apple Silicon has recorded a native `linux/arm64/v8`
nine-target comparison run end to end; completing comparison, performance, and
decomposition on the release candidate remains its final qualification gate.
Windows 11 x86-64 with Docker Desktop's WSL 2 backend has also completed a native
`linux/amd64` nine-target comparison end to end, including verification and
pairwise analysis; its full release-candidate qualification gate remains required.
Controller CI alone does not qualify target images. Record the host
OS and actual Docker architecture with successful evidence before expanding a
platform claim; emulated AMD64 execution on Apple Silicon is not native ARM64
qualification.

Windows evidence recorded on 2026-09-17:

- Host: Windows 11 Pro x86-64, build `10.0.26200.9457`; WSL `2.7.14.0`,
  Linux kernel `6.18.33.2-2`; Docker Desktop `4.91.0` using WSL 2.
- Controller: HeatStressBench `1.0.0`, clean commit
  `d4858e060fc802b8340556d4e6108366ead3efb8`.
- Run: `.hsb/runs/wbgt-comparison-20260917-194600`, NASA POWER
  `2025-01-01` through `2025-12-31`, 102,723 accepted rows.
- All nine target units succeeded and were verified, with `linux/amd64` image
  platforms recorded in the manifest; pairwise analysis succeeded. A full
  `hsb verify RUN --workers 2` also succeeded.

This records comparison coverage; performance, decomposition, and the remaining
release-candidate checks below still apply. Run artifacts remain local under
ignored `.hsb/` storage.

## Candidate checkout and offline checks

Use the same clean commit on every host. Before the tag exists, check out the
candidate branch; after publication, use the annotated release tag. Do not pull or
edit source between running, resuming, verifying, and regenerating an analysis:
mutating run operations require the original controller source identity.

```sh
git status --short
git rev-parse HEAD
uv sync --locked --all-extras --dev
uv lock --check
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build
uvx --from twine==7.0.0 twine check dist/heatstressbench-1.0.0-py3-none-any.whl dist/heatstressbench-1.0.0.tar.gz
docker info --format '{{.OSType}}/{{.Architecture}}'
```

These commands also work in PowerShell. On Windows, use an LF-preserving checkout
(`git config core.autocrlf false` before checkout) and start Docker Desktop with
Linux containers. See CONTRIBUTING.md for host setup and symlink-test permissions.
CI separately installs and smoke-tests both distributions in clean environments.

## Nine-target end-to-end checks

Generate the same schema-validated inputs on each host, then execute all three
purposes. Source acquisition and image builds require network access on first use.

```sh
uv run python scripts/generate_release_candidate_configs.py .hsb/configs
uv run hsb doctor .hsb/configs/release-comparison.yaml
uv run hsb run .hsb/configs/release-comparison.yaml
uv run hsb doctor .hsb/configs/release-performance.yaml
uv run hsb run .hsb/configs/release-performance.yaml
uv run hsb doctor .hsb/configs/release-decomposition.yaml
uv run hsb run .hsb/configs/release-decomposition.yaml
```

The generated configurations write runs beneath `.hsb/qualification/`. Retain the
exact run paths printed by each command. For each run, execute `hsb status RUN
--json` and `hsb verify RUN --workers 2` through `uv run`; all nine targets must
complete. Regenerate comparison and decomposition analysis with `hsb analyze RUN
--overwrite`. On a separate small comparison run, interrupt execution, then use
`hsb resume RUN` and verify completion without rerunning successful units.

Also exercise small NASA POWER and ERA5 native fixtures on each claimed host;
use bounded samples, not the full annual benchmark. Confirm that native input
projection, target image platform, verification, and analysis all work. Retain
configuration files, commit/version, host and Docker details, console logs,
run/bundle manifests, verification reports, and qualification outputs together.

The `Release candidate target qualification` workflow runs the generated checks
on Linux AMD64 and uploads `.hsb/qualification/` as evidence. Run it on the exact
candidate commit. The `CI` workflow can also be dispatched on that branch before
merge. A target failure blocks qualification of that platform. Same-platform
reruns must preserve deterministic results; cross-architecture numerical identity
is not required. Scientific plausibility of upstream outputs is not a gate:
HSB verifies execution, provenance, transport, and target-defined composition.
Unavailable derived evidence must not invalidate finite target outputs.

## Prepare and publish v1.0.0

1. Complete the checks for every claimed platform and review the evidence.
2. Confirm the package version and CITATION.cff both say `1.0.0`. Review
   RELEASE_NOTES.md, installation instructions, platform scope, and limitations.
3. Configure the protected GitHub `release` environment and branch/tag protection.
   Set repository visibility for publication. If using Zenodo, enable the repository
   integration before publishing the release and validate CITATION.cff metadata.
4. Create and push the annotated `v1.0.0` tag on the reviewed, clean commit. The
   workflow validates tag/version equality and prepares the draft and its assets.
5. Review the draft notes, artifacts, SHA256SUMS, provenance attestations, and target
   catalogue. Publish the draft manually after qualification is accepted. If Zenodo
   archival is enabled, check its resulting record and link the DOI from the release.

The workflow refuses to overwrite an already published release. Retry draft
preparation from the same tag if necessary; after publication, corrections require
another version. Do not move the release tag or replace published artifacts.

## Historical ERA5 benchmark

Sealing the full ERA5 run is independent of the software release. Run a full
`hsb verify`, retain its report and verifier identity, preserve the original
producer revision/version and manifests, and document retention of external
source data and exact runtime images. Verification from another source revision
is non-persisting; retain its report separately. Do not relabel a historical run
as produced by v1.0.0. Source-code archival does not archive the external benchmark
results, datasets, or runtime images.

# Releasing HeatStressBench

Releases are manual GitHub source releases. There is no PyPI publication, release
workflow, or uploaded wheel, source-distribution, checksum, or evidence asset.
Pushing a tag performs no publication action.

## Qualification

Use the same clean commit on every claimed host:

| Host | Target platform | Status |
|---|---|---|
| Linux x86-64 | `linux/amd64` | Release ready |
| Windows 11, Docker Desktop with WSL 2 | `linux/amd64` | Release ready |
| macOS Apple Silicon | `linux/arm64/v8` | Release ready |

The platform gate covers comparison, performance, decomposition, recovery,
verification, analysis, deterministic rerun, packaging, and bounded NASA POWER
and ERA5 fixtures. Native GURS aggregation must be exercised where the fixture
and host setup permit it. Controller CI alone does not qualify target execution,
and emulated AMD64 on Apple Silicon does not establish ARM64 coverage.

Run the offline and local-package checks from a clean checkout:

```sh
git status --short
git rev-parse HEAD
uv sync --locked --all-extras --dev
uv lock --check
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build
uvx --from twine==7.0.0 twine check dist/*
docker info --format '{{.OSType}}/{{.Architecture}}'
```

The build output is test evidence only; do not upload it to the release. On
Windows, use an LF-preserving checkout and Linux containers. See
[CONTRIBUTING.md](CONTRIBUTING.md#windows) for host setup and symlink permissions.

Generate and run all three nine-target configurations:

```sh
uv run python scripts/generate_release_candidate_configs.py .hsb/configs
uv run hsb doctor .hsb/configs/release-comparison.yaml
uv run hsb run .hsb/configs/release-comparison.yaml
uv run hsb doctor .hsb/configs/release-performance.yaml
uv run hsb run .hsb/configs/release-performance.yaml
uv run hsb doctor .hsb/configs/release-decomposition.yaml
uv run hsb run .hsb/configs/release-decomposition.yaml
```

For each run, record `hsb status RUN --json`, run `hsb verify RUN --workers 2`,
and regenerate required analysis with `hsb analyze RUN --overwrite`. Confirm a
same-platform exact rerun is deterministic.

Exercise both recovery boundaries on bounded runs:

- Interrupt one target; resume must retry only that incomplete unit.
- Interrupt the controller after all units commit but before finalization; the
  run must be terminal `failed`, and resume must verify/finalize without rerunning
  a target.

Also run bounded native NASA POWER and ERA5 fixtures. Retain configuration,
revision, host/Docker identity, logs, manifests, verification reports, and local
qualification results. Keep this evidence outside the GitHub release.

The 2026-09-17 Linux qualification used Ubuntu 24.04.5, kernel 7.0.0-30-generic,
Docker Engine 29.8.0, and native `linux/amd64` at commit
`045eb19e5eb8ea6db293e71c84546f4529cd5de0`. Local evidence is under
`.hsb/qualification/linux-045eb19/`. Windows and macOS qualification details are
retained with their host-local evidence.

## Publish v1.0.0

1. Confirm all platform gates passed on the reviewed commit.
2. Confirm the package version and `CITATION.cff` say `1.0.0`, and review
   `RELEASE_NOTES.md`.
3. Create and push the annotated tag.
4. Create a draft GitHub release from that existing tag, using release notes only.
5. Review and publish the draft manually.

```sh
version="$(uv run python -c 'import heatstressbench; print(heatstressbench.__version__)')"
test "$version" = "1.0.0"
git status --short
git tag -a v1.0.0 -m "HeatStressBench 1.0.0"
git push origin v1.0.0
gh release create v1.0.0 --draft --verify-tag --title v1.0.0 \
  --notes-file RELEASE_NOTES.md
```

Do not pass files to `gh release create`. GitHub supplies its standard source
archives. After publication, corrections require a new version; never move the
published tag.

If Zenodo archival is desired, enable it before publication and validate the
resulting metadata and DOI separately.

## Historical ERA5 benchmark

The full ERA5 benchmark is independent of the software release. Preserve its
original producer revision, manifests, verification report, source data, and
runtime-image identities; do not relabel it as produced by v1.0.0.

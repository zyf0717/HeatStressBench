# Releasing HeatStressBench

The release workflow is tag-triggered but must not be used until every gate below
is complete.

## Release candidate

1. Start from a clean checkout and run `uv lock --check`, both Ruff checks, the
   complete pytest suite, `uv build`, and `twine check`.
2. Run the `Release candidate target qualification` workflow. Retain its Linux
   AMD64 evidence artifact. Its checked-in generator validates the comparison,
   performance, and decomposition configurations against the current schema before
   target execution.
3. Repeat the generated comparison, performance, and decomposition configurations
   on Windows x86-64 with Docker Desktop Linux containers and on Apple Silicon with
   native Linux ARM64 containers.
4. On each host, exercise a small NASA POWER and ERA5 fixture, verification,
   interrupted-run resume, and analysis regeneration. Confirm the recorded image
   platform and terminal bundle hashes.
5. Do not require numerical identity between CPU architectures. Contract coverage,
   statuses, deterministic same-platform reruns, and decomposition recomposition
   must pass. A target failure blocks support for that platform.

The full 2001–2025 NASA POWER benchmark is not a release gate.

## Go-live prerequisites

1. Replace `1.0.0.dev0` with `1.0.0` in the single package version source and in
   `CITATION.cff`.
2. Build and install both distributions from a clean checkout. Recheck that the
   `heatstressbench` PyPI name is available.
3. Enable GitHub private vulnerability reporting and branch/tag protection.
4. Keep the repository private until go-live. Then make it public, configure the
   protected GitHub `release` environment, and configure the PyPI pending Trusted
   Publisher for `.github/workflows/release.yml` and that environment.
5. Create and push an annotated `v1.0.0` tag. The workflow validates tag/version
   equality, builds once, creates provenance/checksum/BOM evidence, publishes the
   same wheel and sdist to PyPI, then publishes the draft GitHub release.

Never rebuild artifacts locally after publication. A failed workflow is resumed
from its retained artifacts or superseded by a new release version.

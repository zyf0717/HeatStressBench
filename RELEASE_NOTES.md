# HeatStressBench 1.0.0

HeatStressBench executes and compares nine outdoor WBGT implementations with
pinned upstream identities, explicit scientific controls, and verifiable results.
This release is distributed as a GitHub source release; package artifacts are not
uploaded.

## Included

- Comparison, native performance measurement, and decomposition with component
  and precursor analysis across nine targets.
- Generated workloads, decomposition sweeps, local CSV, NASA POWER, and ERA5
  dataset routes, including automatic ERA5 wind-terrain selection where supported.
- Resumable execution, full content verification, CSV/Parquet result transport,
  and run manifests binding dataset, configuration, source, and image identities.
- Shared runtime runners with one primary adapter per target. The consolidation
  preserves target operations, numeric outputs, status handling, and row order.
- Decomposition evidence may be unavailable independently of finite target
  results. Diagnostic analysis records that availability without reclassifying
  or changing upstream component temperatures or WBGT.

## Platform scope

The controller supports Python 3.11–3.14. Linux x86-64, Windows 11 with Docker
Desktop's WSL 2 backend, and macOS Apple Silicon are qualified as release ready
for native AMD64, AMD64, and ARM64 target execution, respectively. Coverage
includes all three purposes, recovery, verification, analysis, determinism,
packaging, and bounded NASA POWER/ERA5 fixtures. See
[RELEASING.md](RELEASING.md) for qualification scope and evidence.

## Interpretation and reproducibility

`ok` means a finite result satisfying the transport contract, not a scientifically
validated temperature. HSB preserves upstream behavior and does not certify
implementations, impose physical plausibility bounds, or use agreement as proof
of correctness. Derived diagnostics can be unavailable for otherwise finite
outputs. Python comparison/decomposition calculates once per invocation and
serializes each requested cycle; performance executes each cycle.

Run contract 9.0 is required. Historical contracts are not migrated; use their
originating revision. Datasets and target runtime images may remain external,
content-addressed dependencies. A software archive alone is not a self-contained
benchmark archive. Historical ERA5 results retain their original producer version
and commit rather than acquiring the release version retrospectively.

Controller interruption now checkpoints active execution as terminal failure.
Resume retries only incomplete units; an interruption after every unit commits
continues through verification and finalization without rerunning targets.

Installation and quick-start instructions are in README.md. Target provenance,
licenses, controls, and limitations are documented in docs/targets.md and the
packaged target catalogue.

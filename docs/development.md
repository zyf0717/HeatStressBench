# Development

Install and run the offline suite with:

```sh
uv sync --locked --all-extras
uv run ruff check src tests
uv run pytest -q
```

Keep dependency direction from configuration/catalogs toward resolution,
preparation, execution, verification, and analysis. `framework` must remain
domain-neutral and cannot import `app`.

New providers are explicit registrations. New target behavior belongs in target
capabilities and generated effective configuration. Do not add parallel
orchestration, another checkpoint file, dataset-specific normal images, or a
static dataset-by-target configuration matrix.

Purpose adapters must not repeat a native solver pass when the target's returned
components define WBGT exactly. Any component-derived WBGT requires equivalence
tests against the target's direct API across representative, boundary, and failure
inputs, including status propagation. Internal target APIs require an immutable
version pin, the narrowest practical import surface, and explicit recipe and
capability provenance.

Large textual results must use deterministic bounded serialization without an
optional high-performance dependency. Tests must cover chunk boundaries, multiple
cycles, numeric precision, statuses, and row order. Solver invocation counts, schemas, exact numeric values, statuses, and input/cycle
ordering must remain invariant across transport-only refactors. Formatting may
change only when parsed values remain exactly equal.

Run-output integrity must not depend on POSIX ownership or read-only mode bits.
Every current result artifact records a safe relative path, role, SHA-256, and byte
size. Resume remains a bounded metadata check; tests for integrity-sensitive changes
must use the full `hsb verify` path.
Current adapters must emit `adapter-report.json` with `target_id` and the exact image
identity. Do not add manifest-name fallbacks, aggregate target-configuration fallbacks,
or runtime defaults for fields resolved into the run manifest.


Adapter implementation lives in `app/resources/adapter-shared/` and one primary
`targets/<target>/adapters/adapter.<language>` per target. See the
[runner contract](../src/heatstressbench/app/resources/adapter-shared/README.md)
for hook ownership, timing boundaries, and qualification requirements. Dataset
profiles select target-owned controls, not separate adapter executables. Keep
scientific branches out of shared runners. The mdljts C diagnostic helper and
build-time equivalence checks remain separate native/verification sources.

# Implementation notes

## Design rules

Scientific data flow is intentionally direct. Provider parsing, normalization,
target projection, adapter transport, result alignment, comparison, timing, and
reporting live in separate cohesive modules. The framework layer remains
domain-neutral and cannot import the application layer.

Do not add runtime plugin discovery, repository-state behavior, task graphs,
implicit normalization, or compatibility aliases. New JSON definitions may
select implemented behavior but must not identify importable modules. A genuinely
new provider or workflow requires an explicit code mapping and tests.

## Correctness conventions

- Use canonical JSON and atomic writes for identity-bearing records.
- Represent exact scientific values with integers or `Decimal`; serialize them
  as decimal strings when JSON floating point would weaken identity.
- Verify paths remain inside declared roots and manifests have closed file sets.
- Preserve rejected, unmatched, and non-success rows rather than silently
  filtering them.
- Keep acquisition separate from normalization so raw source bytes remain
  inspectable.
- Keep network and large target builds outside the standard test suite.

Adapters must validate the requested public operation and supported
configuration fields, emit their exact effective configuration, preserve input
row order and identity, and record input/output digests. Configuration identity
must not be reduced to a hard-coded expected digest because local definitions
are a supported input path.

## Adding resources

Packaged resources live under `src/heatstressbench/app/resources` and must be
registered in `index.json`. Tests require six targets, six profiles, four runs,
17 configurations, and two WBGT capability matrices at present. If the catalog
changes intentionally, update the index, relevant closed validators, adapters,
documentation, and resource-count tests together.

Target additions require at minimum a recipe, capabilities file, adapter,
Docker environment, immutable upstream identity, informational tested-runtime
record, license and redistribution analysis, and transport tests. Provide
generated, NASA POWER, and ERA5 variants wherever the target supports those
profiles.

## Commit conventions

Use Conventional Commits in the form `<type>[optional scope][!]: <description>`.
Allowed types are `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`,
`refactor`, `revert`, `style`, and `test`. Use `!` or a `BREAKING CHANGE:` footer
for incompatible changes. Do not invent project-specific type prefixes.

## Test strategy

The standard suite is offline. It covers deterministic Generator N bytes,
generic and provider-specific bundles, campaign manifests and resume behavior,
vectorized ERA5 workload equivalence, bounded materialization/execution
scheduling and cleanup, comparison math, NIOSH consequences, execution helpers,
run state, the CLI, adapter/resource contracts, and the framework dependency
boundary. Docker target builds and remote NASA/ERA5 acquisition are deliberate
operator workflows rather than unit-test prerequisites.

See the top-level [Development guide](../DEVELOPMENT.md) for commands and
supported Python versions.

# Execution and diagnostics

`hsb validate CONFIG` performs safe YAML parsing, strict schema validation,
catalog and target-version resolution, generated target configuration checks,
local input validation, optional dependency checks, credential checks, Docker
availability, and output-path checks. It does not acquire remote data, build
images, or execute targets.

`hsb doctor [CONFIG]` provides a read-only environment report. With a config it
checks only the provider and optional dependencies that config requires.

`hsb run CONFIG` validates first, prepares the dataset, automatically reuses or
builds each target image, writes immutable execution identity, executes bounded
shards or performance rounds, validates and checkpoints each output inline,
finalizes aggregate verification coverage, performs requested analysis, and
writes the final bundle inventory. Explicit `hsb verify RUN [--workers N]` is the
separate full-artifact audit operation.

Every execution unit records attempts atomically in `state.json`. A crash leaves
either the prior complete JSON value or the next complete value. Resume skips
successful units. Comparison scheduling bounds materialization and target
concurrency; performance scheduling uses deterministic cyclic target order.

Known input and operational failures are rendered without Python tracebacks.
Use `--debug` for unexpected failures. Target failures identify the unit,
timeout or return code, and retained diagnostic location where available.

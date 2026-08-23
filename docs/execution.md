# Execution and diagnostics

`hsb validate CONFIG` performs safe YAML parsing, strict schema validation,
catalog and target-version resolution, generated target configuration checks,
local input validation, optional dependency checks, credential checks, Docker
availability, and output-path checks. It does not acquire remote data, build
images, or execute targets.

`hsb doctor [CONFIG]` provides a read-only environment report. With a config it
checks only the provider and optional dependencies that config requires.

`hsb run CONFIG` performs validated resolution, execution, inline verification,
requested analysis, and terminal inventory. `hsb verify RUN [--workers N]` is a
separate full-artifact audit.

Comparison shards may run concurrently within manifest limits; `state.sqlite`
uses WAL transactions to serialize durable mutations without rewriting unrelated units.

```mermaid
sequenceDiagram
    participant E as Run engine
    participant D as Dataset adapter
    participant S as state.sqlite
    participant C as Target container
    participant R as Result store

    E->>D: Materialize one bounded shard
    D-->>E: Per-target workloads, maps, digests, and rejections
    loop Targets in manifest order
        E->>S: Read cached unit evidence
        alt Verified artifact is still present
            S-->>E: Skip completed unit
        else Unit requires execution
            E->>S: Checkpoint running attempt
            E->>C: Purpose + workload profile + effective configuration + image identity
            C-->>E: One purpose-specific artifact or failure
            alt Container and result contract succeed
                E->>R: Validate, convert, and atomically commit
                R-->>E: Content-bound result record
                E->>S: Checkpoint succeeded unit + verification evidence
            else Execution or validation fails
                E->>S: Checkpoint failure + retained log path
            end
        end
    end
    Note over E,S: After every planned unit succeeds
    E->>S: Record aggregate verification coverage
```

Performance purpose uses the same resolved identities and atomic unit history, but
materializes one combined workload per target, calibrates a common timeout, runs
warmups, and measures targets in deterministic cyclic order. Native calculation
time is primary; wall time remains an operational diagnostic. Bounded unit reports
are validated into state, while `observations.csv` and `summary.json` are retained
instead of comparison result shards.

All purposes cross the same controller execution unit. The target dispatcher gets
the purpose and semantic workload profile explicitly; target computation
configuration is purpose-independent. Adapters emit the final comparison or
decomposition row schema directly. The controller validates the adapter report,
hashes the retained artifact, and is the sole writer of `result-manifest.json`.
The adapter report and controller manifest are distinct current-format contracts:
adapters must emit `adapter-report.json` with the exact resolved image identity,
and the controller does not reinterpret a result manifest as an adapter report.

Comparison and decomposition adapters maintain a minimal-native-solve invariant:
no target solver is repeated solely to obtain WBGT after its components are
available. Direct multi-output APIs are called once; exact target-defined WBGT is
composed from component results where required. Performance-purpose native timing
continues to exercise each target's direct WBGT path.

Calculation and result transport are separate costs. Native calls produce bounded
component vectors or scalar buffers; adapters serialize the final retained schema
directly. R adapters assemble and write at most 50,000 rows per chunk, avoiding
row-at-a-time interpreter calls without buffering an entire multi-cycle result.

SQLite transactions mean a crash leaves either the prior or next complete unit
checkpoint. Resume reconciles indexed state with committed result manifests and
skips structurally complete verified units; `hsb verify` rehashes their content.

`operational-timings.jsonl` separates `materialization_queue_wait`,
`execution_queue_wait`, `shard_execution`, `container_execution`, result
finalization, `unit_checkpoint_write`, and `state_checkpoint_write`. One terminal
`scheduler_summary` event records configured concurrency and observed high-water
marks for materializing, executing, and prepared-waiting shards. These events are
diagnostic and are not scientific result authority.

Known input and operational failures are rendered without Python tracebacks.
Use `--debug` for unexpected failures. Target failures identify the unit,
timeout or return code, and retained diagnostic location where available.

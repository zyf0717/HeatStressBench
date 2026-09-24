# Adapter ownership and runtime contract

Each normal target image has one primary `adapter.py`, `adapter.R`, `adapter.jl`,
or compiled C adapter. `adapter-dispatch.sh` selects its native runtime runner.
The external invocation is unchanged:

```
INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG
```

`HSB_WORKLOAD_PROFILE` identifies the projection. Canonical/decomposition profiles
use generated controls; NASA POWER/ERA5 profiles require `mode: native-use`.
Configuration is controller-owned canonical JSON. The dispatcher validates common
identity/profile fields before any purpose executes. Target modules retain their
existing field/control checks; the runner does not impose new scientific defaults.

## Ownership

- **Shared runner:** invocation, cycle orchestration, CSV formatting, bounded
  serialization, report generation and image/configuration identity.
- **Target module:** input policy, timestamp interpretation, wind/terrain and
  radiation controls, upstream API calls, status interpretation and evidence.
- **Build helpers:** independent equivalence checks remain separate. mdljts retains
  its C diagnostic helper because it links the native upstream ABI.

`adapter-realistic.*` previously meant NASA POWER; `adapter-era5.*` meant ERA5.
`adapter-common.*` was inconsistent across targets. Those entry points and the
multi-target decomposition adapters are removed. Comparison and decomposition
now share target component hooks; only decomposition requests precursor evidence.

## Hooks

| Runtime | Target interface | Timing and output |
| --- | --- | --- |
| Python | `prepare`, `performance`, `components`, `metadata` | Prepared workload starts with row IDs. Performance returns `(values, statistics)`; components return `(globe, wet, wbgt, evidence_columns)`. The runner times performance only. |
| R | `prepare` returns row IDs and performance/component closures plus metadata | Performance returns a WBGT component and measured duration; components call `emit(ordinals, result)` with full vectors or bounded blocks. Evidence is evaluated within serialization chunks. |
| Julia | `prepare`, `calculate`, `result_row`, `evidence_row`, `diagnostic_row`, `metadata` | The runner times `calculate` for performance; target hooks interpret results and optional diagnostics outside the timed region. |
| C | `prepare`, `calculate`, `release`, `metadata`, declared in `runner.h` | Target calculation returns one row, its statuses/evidence and native call duration. The runner streams rows; the shell writes hashed reports. |

Helpers are native to each runtime; there is no cross-language execution layer.
Python support includes Kong-Huber's Python 3.8 runtime.

## Behavior to preserve

- Performance uses the qualified upstream WBGT entry point. HeatStress uses its
  returned WBGT and components for all purposes; other component paths retain
  their exact composition, precision, call counts and failure classifications.
- Performance executes each cycle. Python components execute once per invocation
  and repeat serialization; R/Julia/C components execute each cycle. This is an
  explicit compatibility constraint, not a new benchmark policy.
- Timed boundaries exclude parsing and serialization. HeatStress uses the same
  bounded batch calls and scalar fallback for all purposes in 49,152-row blocks;
  R output uses 50,000-row chunks; Kong retains its existing partition/block bound.
- Native versus canonical settings remain explicit in each target. Do not share
  humidity, timestamp, solar, wind or pressure calculations merely because their
  names match. Kwodzicki copies solar input for every upstream call.
- Outputs retain schemas, exact parsed values, statuses, missingness and cycle/input
  order. Scientific fixes require separate review. Image/revision/content hashes
  and timing measurements can change; textual float formatting is not a value.

## Packaging and verification

`targets.service._shared_adapter_files` supplies the same dependency list to image
inventory and build-context copying. Every consumed shared source is hashed, so
runner changes invalidate affected image identities. No per-dataset image exists.

Test target hooks against controlled kernels, including non-finite results,
pressure sweeps, mixed terrain, multiple cycles and evidence-disabled calls. Test
serialization across chunk boundaries. Validate baseline/candidate images on all
supported profile/purpose combinations under matching upstream/runtime versions;
compare schemas and values exactly, then run build-time equivalence checks and the
full controller suite. ERA5 validation uses seasonal real-data samples unless
an annual run is explicitly requested.

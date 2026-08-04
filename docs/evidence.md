# Local evidence and pins

Evidence is an optional, local record of what the application observed. It is
not required for execution and does not qualify, approve, or validate a result.
Commands that acquire, build, verify, prepare, check, run, resume, or report
record evidence by default.

## Store layout

The default store is `.hsb/evidence`; select another store with the global
`--evidence-root PATH` option.

```text
.hsb/evidence/
  records/
    software-<digest>/
      record.json
      artifacts/application/...
    <kind>-<utc>-<random>/
      record.json
      artifacts/...
  pins/
    <name>.json
```

The sibling `.hsb/work` directory contains mutable run workspaces and is not
itself evidence.

## Records

A terminal operation record contains:

- its unique ID, kind, method, UTC creation time, and succeeded/failed status;
- the command subject and runtime platform/Python context;
- copied artifacts with a closed path, size, and SHA-256 inventory;
- dependency record IDs, failure messages, limitations, and retention facts;
- an `exploratory: true` marker.

The first recorded operation for an installed application creates a software
record containing the application package and its inventory. Later records
depend on that immutable software snapshot. Run bindings using `record:` or
`pin:` add the referenced record to the new run record's dependency list.

Artifact copying occurs through a staging directory followed by an atomic
rename. Evidence cannot contain its own store. Failed terminal operations are
valid records but normally have no output artifacts.
Operations writing to the same local evidence root should be serialized; the
store does not coordinate concurrent writers.

## Using records

```sh
uv run hsb evidence list
uv run hsb evidence show record:<id>
uv run hsb evidence verify record:<id>
```

Verification recalculates every locally present artifact inventory, validates
record identities, and recursively verifies dependencies. If a record declares
rights-restricted or otherwise unavailable external material in its retention
facts, verification reports that declaration rather than pretending those bytes
were retained.

Pass `--no-evidence` to a recording operation for disposable execution. Pass
`--pin NAME` to record and immediately pin the result. These flags are mutually
exclusive.

## Pins

A pin is an immutable name for one root record plus its complete dependency
closure. It stores each record ID and the SHA-256 digest of its `record.json`.

```sh
uv run hsb evidence pin record:<id> --name comparison-001
uv run hsb evidence show pin:comparison-001
uv run hsb evidence verify pin:comparison-001
```

Reusing a pin name for the same closure is idempotent; attempting to move it to
different evidence fails. Copy the complete evidence directory—not selected
record folders—for backup or transfer, then verify the pin at the destination.

Run inputs accept `record:<id>` and `pin:<name>`, but the referenced record must
contain exactly one top-level artifact. This makes data-build and target-check
records convenient inputs while rejecting ambiguous multi-artifact records.

Evidence proves local byte identity and dependency structure only. It does not
prove upstream authenticity beyond recorded identities, scientific suitability,
target correctness, empirical validity, or publication readiness.

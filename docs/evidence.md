# Local evidence and pins

Evidence is an optional local observation, not an execution prerequisite or a
scientific qualification. Commands record by default and accept
`--no-evidence`. The default store is `.hsb/evidence`; `--evidence-root`
selects another directory.

Each terminal operation becomes an immutable directory containing canonical
`record.json` and digest-listed artifacts. Failed terminal operations are valid
records. Interrupted work remains under `.hsb/work` and may be resumed.

A pin names one terminal record and the transitive closure of its record
dependencies. Pin names do not move. Verification checks record bytes and every
locally available artifact. Rights-restricted unavailable material remains an
explicit identity and non-retention statement.

Copy the complete evidence directory for backup or transfer, then run
`hsb evidence verify`. A pin remains exploratory and does not imply correctness,
publication readiness, or endorsement.


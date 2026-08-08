# Targets

The initial release packages six pinned WBGT targets: HeatStress, HeatStressR,
HeatStress.jl, Liljegren C, thermofeel, and pywbgt. `hsb init` writes their
explicit versions so a saved config cannot silently follow catalog updates.

Each target recipe records upstream identity, acquisition policy, licensing and
redistribution constraints, adapter/build inputs, and supported WBGT operation.
Each capability record distinguishes configurable, fixed, internally derived,
and transformed scientific controls.

Resolution generates `targets/<target>.json` for the selected dataset semantics.
These snapshots explicitly preserve non-equivalent API behavior such as wind
height handling, radiation partition, solar timing, solver tolerance, pressure,
and internal derivation policies.

There is one normal runtime image per target. Generated, NASA POWER, ERA5, and
strict CSV data are projected on the host to the adapter workload expected by
that same image. A separate probe image is permitted only for advanced component
decomposition when normal adapters cannot expose the probes safely.

Normal runs build or reuse matching images automatically. `hsb target ...` is a
secondary diagnostic interface for inspecting recipes and isolated adapters.

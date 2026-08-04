# HeatStressBench

HeatStressBench is an exploratory application for comparing heat-stress
implementations on explicit generated and environmental inputs. Agreement is
advisory: the application does not certify implementations, establish equation
conformance, or provide empirical validation.

The `hsb` command ships its WBGT data profiles, current target recipes, and run
definitions. Evaluated packages run in isolated containers and are never
installed into the application environment.

Evidence is local. Commands record under `.hsb/evidence` by default; use
`--no-evidence` for disposable work or `hsb evidence pin` to freeze a local
dependency closure. Neither recording nor pinning changes the exploratory
status of a result.

```sh
uv sync --locked
uv run hsb info
uv run hsb data list
uv run hsb target list
uv run hsb run list
```

The fresh repository contains no inherited reports, runs, target lifecycle
records, resolved images, or promoted datasets. See [the architecture](docs/architecture.md)
and [evidence model](docs/evidence.md).

The complete command surface is:

```text
hsb info
hsb data list|acquire|build|verify
hsb target list|show|prepare|check
hsb run list|validate|start|resume|report
hsb evidence list|show|verify|pin
```

Resource arguments accept packaged IDs or `path:<definition.json>`. Run input
bindings use `path:<path>`, `record:<id>`, or `pin:<name>`. The only conceptual
renames from the archived application are `workload` to `data` and `campaign`
to `run`; old commands are not aliases.

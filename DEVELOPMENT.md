# Development

HeatStressBench supports CPython 3.11 through 3.14 and recommends Python 3.12.

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build
```

The standard checks are offline and do not build or execute evaluated targets.
Target installations and exploratory output belong under ignored `.hsb/`
storage or the local container engine, never the trusted development
environment.

Keep `heatstressbench.framework` independent of `heatstressbench.app`. Add
scientific behavior directly to the application at its lowest cohesive module;
avoid plugin discovery, task graphs, repository-state dependencies, and
compatibility layers.


# Development

HeatStressBench supports CPython 3.11 or newer and recommends Python 3.12 for
development. The project uses uv for locked environments and Hatchling for
distributions.

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build
```

## Windows

Use Docker Desktop with the WSL 2 backend and Linux containers for target builds
and campaigns. Its initial installation requires Windows elevation. Start Docker
Desktop and open a new terminal after installation so that `docker` is available
on `PATH`; verify the backend with `docker info` before preparing targets.

The global ERA5 downloader uses a non-blocking OS-native file lock, including
`msvcrt` byte-range locking on Windows, to reject concurrent writers to one
acquisition directory. General CLI startup lazily imports global ERA5 support.
Native Windows target checks currently leave their read-only staging files under
`.hsb/work`; WSL 2 remains the clean execution path until cleanup clears Windows
file attributes before removing those workspaces. Native test runs also require
an LF-preserving checkout (`core.autocrlf=false`) for byte-canonical JSON and
Windows Developer Mode or elevation for symlink-security tests.

Run one focused module while developing:

```sh
uv run pytest tests/test_comparison.py
uv run pytest tests/test_campaigns.py
uv run --extra era5 pytest tests/test_sharded_campaigns.py
uv run --extra era5 pytest tests/test_era5_sharded_campaigns.py
```

The standard checks are offline and do not build or execute evaluated targets.
Raw acquisitions, normalized data, campaigns, transient work, and target
installations belong under ignored `.hsb/` storage or the local container
engine, never the trusted development environment.

Keep `heatstressbench.framework` independent of `heatstressbench.app`. Add
scientific behavior directly to the application at its lowest cohesive module;
avoid plugin discovery, task graphs, repository-state dependencies, and
compatibility layers.

Resource definitions under `src/heatstressbench/app/resources` ship in wheels.
When changing one, update the index or closed validator that owns it and run the
resource/structure tests. See [implementation notes](docs/development.md) for
format and adapter invariants.

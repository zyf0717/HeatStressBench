# Development

Install and run the offline suite with:

```sh
uv sync --locked --all-extras
uv run ruff check src tests
uv run pytest -q
```

Keep dependency direction from configuration/catalogs toward resolution,
preparation, execution, verification, and analysis. `framework` must remain
domain-neutral and cannot import `app`.

New providers are explicit registrations. New target behavior belongs in target
capabilities and generated effective configuration. Do not add parallel
orchestration, another checkpoint file, dataset-specific normal images, or a
static dataset-by-target configuration matrix.

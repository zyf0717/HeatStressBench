# Kong & Huber PyWBGT v1.0.0 qualification harness

This directory remains the immutable qualification harness and evidence. The production target added after
qualification lives under `src/heatstressbench/app/resources/targets/kong-huber-pywbgt/`. The harness Docker build fetches commit
`b40942b66184e20efbcdc267d672aed009390956`, verifies the frozen archive and source hashes, copies only
the two `.pyx` files and setup scripts, and builds generated C and shared objects inside the image.

## Build matrices

The Dockerfile defaults to the modern unchanged-build matrix. Build `unmodified-wbgt` and
`unmodified-coszenith` separately so each complete failure is retained.

The successful historical wrapper matrix uses:

```text
BASE_IMAGE=python:3.8.12-slim-bullseye@sha256:a2d8844be9a3d5df8cd64c11bba476156cbfe5991db643c83e88ae383c15b5d0
NumPy=1.22.2 SciPy=1.8.0 Cython=0.29.28 setuptools=60.9.3 wheel=0.37.1
xarray=2022.3.0 cftime=1.6.0
```

Build it from the repository root:

```bash
docker build --platform linux/amd64 --progress=plain --target runtime \
  --build-arg BASE_IMAGE=python:3.8.12-slim-bullseye@sha256:a2d8844be9a3d5df8cd64c11bba476156cbfe5991db643c83e88ae383c15b5d0 \
  --build-arg NUMPY_VERSION=1.22.2 --build-arg SCIPY_VERSION=1.8.0 \
  --build-arg CYTHON_VERSION=0.29.28 --build-arg SETUPTOOLS_VERSION=60.9.3 \
  --build-arg WHEEL_VERSION=0.37.1 --build-arg XARRAY_VERSION=2022.3.0 \
  --build-arg CFTIME_VERSION=1.6.0 \
  -t heatstressbench/kong-huber-pywbgt-qualification:historical \
  -f qualification/kong-huber-pywbgt/Dockerfile \
  qualification/kong-huber-pywbgt
```

`REBUILD_ID` exists only to invalidate the native compilation layer for the independent reproducibility
build. It does not enter any compiler option or source file.

## Probes and adapter

The runtime entry point is Python. Mount `fixtures/` and `evidence/`, then invoke
`/opt/qualification/probe.py`, `adapter.py`, `raw_failure_probe.py`, or `failure_supervisor.py`.
`adapter.py` accepts HSB native-base CSV, defaults to a one-hour interval and NASA's 10 m wind, groups
by exact latitude/longitude, and preserves input order. Raw qualification mode is the default. The upstream-notebook
policy is selected with `--cosine-policy documented-sentinel`; it retains raw `coszda` in output but passes `-0.5`
where raw `coszda <= 0` to native `fdir` and the solvers. `--direct-fraction-policy input` exists only for the audit;
the recommended path retains native `fdir`.

`host.py` provides four host-side commands:

```text
materialize DATASET OUTPUT_DIR RETAINED_RESULT_ROOT
sample WORKLOAD ROW_MAP OUTPUT_CSV METADATA_JSON
fixture-compare KONG_CSV ARGONNE_CSV OUTPUT_JSON
compare KONG_FULL_CSV RETAINED_RESULT_ROOT OUTPUT_JSON
```

`audit.py` joins raw, documented-sentinel, input-direct-fraction, row-map, and Argonne artifacts to produce the
tracked location/regime breakdown. `strict_coszenith_probe.py` isolates the `-Ofast` finite-math interaction in the
source's true-polar `isnan(h_sunrise)` branch.

The real-data inputs and row-level outputs are intentionally retained outside Git under
`.hsb/qualifications/kong-huber-pywbgt/20260901-v1/`. The tracked report records their exact hashes.

## Licensing

Upstream is attributed to QINQINKONG/PyWBGT under CC BY-NC-SA 4.0. No upstream source or derived image
is distributed here. The production recipe prohibits image/source redistribution and still requires a separate
redistribution/licensing review before publication.

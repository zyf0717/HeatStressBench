Upstream revision: `QINQINKONG/PyWBGT` tag `v1.0.0`, commit `b40942b66184e20efbcdc267d672aed009390956`, tree `5b76fe130d7f9bc690e96cafc8ee599d8efd82c5`
Build environment: successful historical matrix on `linux/amd64`: Python 3.8.12, NumPy 1.22.2, SciPy 1.8.0, Cython 0.29.28, setuptools 60.9.3, wheel 0.37.1, GCC 10.2.1, `libgomp1` 10.2.1-6
Unmodified build result: failed in both matrices; historical WBGT and coszenith reach GCC then reject `-qopenmp`; modern WBGT first fails Cython 3.3 callback exception compatibility and modern coszenith reaches GCC then rejects `-qopenmp`
Required build changes: HSB-owned setup wrapper changes only `-qopenmp` to `-fopenmp`; historical toolchain pins; runtime-only xarray 2022.3.0 and cftime 1.6.0 plus pinned transitive packages
Numerical source modified? no
Standard forcing sufficient? yes
Additional forcing required: none; the declared one-hour interval is sufficient
Solar preprocessing: native `cosza` + `coszda` + `WBGT.fdir`, radians, exact-location batches, `(rows,1,1)` contiguous float64; the documented adapter replaces non-positive solver `coszda` with `-0.5` while retaining raw `coszda` as evidence
2m/10m wind behaviour: `is2mwind=True` uses supplied wind; `False` invokes Kong's internal 10 m to 2 m conversion; NASA POWER used `False`
Vector/failure behaviour: float32/float64, one-row, 1-D, native 3-D, non-contiguous, and 100-row inputs accepted; mixed invalid vector did not abort; subprocess retry/split/singleton supervisor is retained
Small-fixture result: documented-sentinel path completed 24/24 with direct/composed WBGT residual `0.0 K`; raw no-sentinel path reproduced the division-by-zero artifact
Real-data screening result: documented-sentinel/native-fdir path completed 102,723/102,723 with no exceptions/retries/splits, 2.748 s wall time, and 342,068 KiB peak RSS; versus Argonne WBGT MAE `0.1686°C`, P99 `1.8769°C`, max `10.3472°C`
HSB adapter changes required: prospective private native-base CSV projection only; Bolton RH, units, exact-location batching, native solar preprocessing, documented `coszda<=0 -> -0.5` solver sentinel, 3-D shape normalization, timestamp behavior, order restoration, and subprocess failure isolation; no public API/schema change
Estimated integration complexity: 3
Recommendation: include

# Kong & Huber PyWBGT v1.0.0 qualification

## Decision

Build class is **B**: the frozen numerical sources build reproducibly with a build-only GCC/OpenMP wrapper.
No equation, constant, tolerance, root bracket, wind conversion, solar calculation, or array loop was edited.
The target satisfies the supplied technical acceptance criteria and is materially distinct from Argonne, so the
rubric result is **include**. Production integration was implemented only after this qualification completed;
the evidence and decision here remain unchanged.

The recommendation carries three mandatory notices:

- The approved raw-helper screen deliberately prohibited clipping/substitution, but the upstream notebook explicitly
  performs `coszda = where(coszda <= 0, -0.5, coszda)` before WBGT calls. Omitting that documented sentinel caused
  all 45,910 `Tg < -200°C` results. They are an adapter-policy artifact, not a valid target result.
- A separate true-polar defect remains: with upstream `-Ofast`, the source's `isnan(h_sunrise)` polar-day branch is
  optimized away. At 70°N summer, `coszda` is zero for 24/24 hours; appending `-fno-finite-math-only` restores all
  24 positive values. NASA's northernmost location is ~62°N, so this did not drive the 12-location screen.
- Upstream is CC BY-NC-SA 4.0. A separate redistribution/licensing review is required before source vendoring or
  publication of a derived image.

## Change classification

| Class | Qualification change | Result |
|---|---|---|
| Numerical source | None. `WBGT.pyx` and `coszenith.pyx` are untouched. | no change |
| Build-only | Historical pins and wrapper replacement of `-qopenmp` with `-fopenmp`; `-Ofast`, `libm`, macro, module names, and Cython sources preserved. | class B |
| Adapter-only | °C→K, hPa→Pa, K→°C, HSB Bolton dew-point RH, radians, exact-location batching, `(rows,1,1)` contiguous float64, native solar chain, documented `coszda<=0 -> -0.5` solver sentinel, original-order restoration. | required |
| Dependency | `coszenith` imports xarray and cftime at module initialization; pins were added only after the import failed without xarray. | runtime constraint |
| Execution | Chunk retry, recursive splitting after a repeated failure, and singleton-shaped subprocess calls are available; no numerical fallback exists. | retained; not triggered by executable rows |

The exact build-wrapper flag delta is retained in `wrapper-change.diff`. There is no numerical-source patch.

## Provenance and build evidence

Source identity:

| Item | Value |
|---|---|
| Repository | `https://github.com/QINQINKONG/PyWBGT` |
| Tag / commit | `v1.0.0` / `b40942b66184e20efbcdc267d672aed009390956` |
| Git tree | `5b76fe130d7f9bc690e96cafc8ee599d8efd82c5` |
| Commit archive SHA-256 | `c039b6a140bbb808bbc1e01b9a84ca8b1b62ebc530ea39d7afd300c87a151478` |
| Canonical source-manifest SHA-256 | `8aeb3329d8d21078602518e4bbb10b9bd92e4c1d2a63976b8775a1572cbbe384` |
| License SHA-256 | `1349a4b6148492b44f629e64eed676612e234fe9a839e4f3b277c1482c8849f1` |
| Architecture | `linux/amd64` (`x86_64`) |

Per-source hashes are in `source-manifest.json` and are asserted both before and after compilation. A clean upstream
checkout passed `git diff --exit-code`; `evidence/logs/source-integrity.log` records the commit, tree, and hashes.
The build downloads the exact commit archive and never copies upstream generated `.c` or bundled `.so` files.

Build matrices:

| Matrix | Pinned environment | Unchanged result |
|---|---|---|
| Modern | `python:3.12.14-slim@sha256:e5c9fa26ffb76e11e0f054f30dc2523a2f9693f0c36c0cf1e39b27e152d899fc`; NumPy 2.5.2, SciPy 1.18.1, Cython 3.3.0, setuptools 84.0.0, wheel 0.48.0 | WBGT: Cython callback requires `noexcept`; coszenith: GCC rejects `-qopenmp`. |
| Historical | `python:3.8.12-slim-bullseye@sha256:a2d8844be9a3d5df8cd64c11bba476156cbfe5991db643c83e88ae383c15b5d0`; NumPy 1.22.2, SciPy 1.8.0, Cython 0.29.28, setuptools 60.9.3, wheel 0.37.1 | Both sources Cythonize; GCC rejects only `-qopenmp`. |

The successful compiler command contains `-O3 ... -fopenmp -Ofast`, links WBGT with `-lm -fopenmp`, and links
coszenith with `-fopenmp`. GCC is Debian 10.2.1; `libgomp.so.1` resolves from the pinned base image
(`libgomp1:amd64=10.2.1-6`). Complete commands, errors, `ldd`, package versions, and environment variables are in
the tracked build/probe logs and `evidence/probe.json`.

Successful qualification image after the independent rebuild:
`sha256:e3600674e4b44d9871913d91ee1fda26877acd7a503991d92ceb3c2a84ace2ac`. The image is local
qualification evidence and was not published.

`coszenith` without the runtime additions fails `ModuleNotFoundError: No module named 'xarray'` after WBGT imports.
The frozen source imports both xarray and cftime. They are package constraints, not meteorological forcing.

## Documentation versus implementation audit

| Concern | Upstream documentation | Frozen implementation | Qualification adapter verdict |
|---|---|---|---|
| Units | Notebook passes K, RH %, Pa, m/s, W/m². | Public signatures and equations consume those units. | correct |
| Solar coordinates/time | Notebook passes UTC interval centers, radian lat/lon, interval length. | `hourangel`, `cosza`, and `coszda` implement that contract, but truncate to integer hours. | correct; truncation retained |
| Solver cosine | Notebook computes `coszda`, then replaces `<=0` with `-0.5` “to avoid division by zero.” | Tg/Tnwb radiation terms contain `cosz**(-1)`; zero remains unsafe even when multiplied by zero. | raw path omitted required documented policy; audited path fixed adapter-only |
| Direct fraction | Notebook uses diffuse radiation when available; otherwise directs users to `WBGT.fdir`. | `fdir` zeros on low `cosza`/zero radiation and otherwise uses `coszda`. | plan-required native `fdir` retained; safer than supplied NASA fraction at transitions |
| Wind height | Notebook says final `False` means supplied 10 m wind is internally converted to 2 m. | `False` dispatches `*_10mwind`; `True` dispatches `*_2mwind`. | correct |
| Composition | README defines `0.7*Tnwb + 0.2*Tg + 0.1*Ta`. | `WBGT_Liljegren` implements exactly that expression. | exact `0.0 K` residual |
| GCC build | README claims unchanged GCC setup commands work. | Both tagged setups pass Intel `-qopenmp`; GCC rejects them. | build wrapper required |
| Polar day | Source has an explicit NaN-based polar-day branch. | Preserved `-Ofast` assumes finite math and defeats that `isnan` branch at 70°N. | real target/compiler limitation; separate from NASA artifact |

## Adapter and probe results

The prototype consumes the existing native-base header. It ignores the supplied `direct_fraction`, derives RH with
HSB's Bolton transformation, converts temperature and pressure units, and groups exact latitude/longitude pairs
because the solar API creates a time-by-grid product. Latitude/longitude are radians. All numerical target inputs are
contiguous float64 `(rows,1,1)` arrays. Calls use native `cosza`, `coszda`, and `fdir`. The raw qualification mode
passes `coszda` unchanged, as required by the original plan. The documentation-audit mode retains raw `coszda` in
evidence but passes `where(coszda <= 0, -0.5, coszda)` to `fdir` and the solvers, matching the upstream notebook.
Output order equals input order.

The probe accepted float32 and float64 inputs, one-element and 100-element 1-D vectors, `(100,1,1)` arrays, and
non-contiguous views. The result dtype was float64. Non-3-D inputs are squeezed; native 3-D input retains 3-D shape.
Repeated 24-row fixture output is byte-identical (SHA-256
`7ea45efbf44e96770e337a30ed95e098be665e363f4c587543d5738c1ee53ac2`).
An independently invalidated native compilation produced the same fixture hash and identical extension hashes:
WBGT `56da0769e9e907f96aeb550ad8d1d64aaf940917256900cead38bd59cdd871d0`, coszenith
`63b73d8aa8ceb1f6ef13f28332889b0a49b03540f45d803f1b1f9495e46522ac`.

Solar cases were finite and within the requested numeric bounds:

- `cosza`: `[-0.9971550121, 0.9971550437]`
- `coszda`: `[0, 0.9971550437]`
- `fdir`: `[0, 0.9]`

They are not behaviorally clean. At 70°N summer, the 24-hour probe has positive `cosza` but zero `coszda` for every
hour. The strict diagnostic proved this is the interaction between `-Ofast` and the explicit `isnan(h_sunrise)`
polar branch: appending `-fno-finite-math-only` restores 24/24 positive values. Across the NASA screen, 573
positive-radiation rows have raw `coszda == 0`; the documented adapter uses `-0.5` only as the solver sentinel.

For timestamps `12:00`, `12:30`, and `13:00`, `cosza/coszda` at 12:00 and 12:30 are identical. The helper derives
hour with `astype('timedelta64[h]')`, truncating sub-hour precision. HSB interval midpoints were passed unchanged with
`interval=1.0`; no compensating timestamp shift was applied.

The wind probe produced 305.205219784 K with `is2mwind=False` and 304.744112879 K with `True`, a 0.461106904 K
difference under identical forcing. Source dispatch confirms only `False` selects the internal 10 m conversion.

The raw mixed vector returned normally: six finite results and one NaN corresponding to the NaN input. The isolated
subprocess call did not abort, so retry/split logic was not entered. Adapter validation marks non-finite inputs,
dew point above air temperature, negative wind/solar, and non-positive pressure without invoking another model.

## Stratified fixture

The 24-row fixture covers cool/warm/hot, dry/humid, low/moderate/high wind, night/low/strong sun, low/normal/high
pressure, and equatorial/mid/high latitudes. Both raw and documented-sentinel paths completed all 24 rows. Direct
WBGT agrees with the independently called components at `atol=1e-10 K`, `rtol=1e-12`; maximum residual is exactly
`0.0 K`. The documented fixture is byte-identical through the finalized image, SHA-256
`ba79ad30a7e4479bf50f46ad55ebf6dc56cb9ef8a2bef4d19dc98bd57e7520c1`.

The documented-sentinel/native-fdir path against pinned Argonne Liljegren C v1.1:

| Component | Mean signed Δ °C | MAE °C | Median abs °C | P95 abs °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|
| WBGT | -0.5268 | 0.8494 | 0.1736 | 3.0926 | 8.3562 | 9.8949 |
| Tg | -1.7528 | 2.7649 | 0.3673 | 11.0350 | 26.8772 | 31.4491 |
| Tnwb | -0.2517 | 0.4256 | 0.1053 | 1.2651 | 4.2583 | 5.1502 |

For contrast, the raw no-sentinel path was:

| Component | Mean signed Δ °C | MAE °C | Median abs °C | P95 abs °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|
| WBGT | -60.2994 | 60.5936 | 1.1345 | 263.0932 | 275.1579 | 278.5348 |
| Tg | -132.6486 | 133.6411 | 4.1742 | 316.6244 | 323.6296 | 325.2298 |
| Tnwb | -48.2424 | 48.4163 | 0.1053 | 288.4097 | 301.3392 | 304.9841 |

The raw differences are caused by omitting the notebook's sentinel, not by composition or unit conversion. Retained
row outputs include forcing, converted inputs, raw solar terms, components, direct/composed WBGT, status, and
exceptions.

## NASA POWER 2025 screen

Materialization reverified the normalized dataset manifest and retained Liljegren workload identity:

| Item | Value |
|---|---|
| Candidate / executable / rejected | 105,120 / 102,723 / 2,397 |
| Locations | 12 |
| Normalized dataset manifest SHA-256 | `34c08ea5903227a2db38ccc9ba9f66607bedbe94ba9146df5b8ef7d868dc555a` |
| Source normalized workload SHA-256 | `7fafca21e50477d7f1708de545912889762ab40e9793a98cf56963305d1a7042` |
| Native-base 10 m workload SHA-256 | `95345265a44107e5c103b786f8e3009b3e218f5908439e7764e2a59660cbc98d` |
| Row-map SHA-256 | `c83dd1db55f3504c7aed1de9624c09977035230311bd0828fbcb9f5cfdcb866a` |
| Fast sample rows / SHA-256 | 1,164 / `d30238f07cb689db2e18e0510df78012df53c3b726bcaea19f3aefe9d9eea2d4` |

The deterministic raw-helper sample stratifies each location by temperature, derived RH, wind, and solar regimes, then includes
pressure extrema and transition anchors. It returned 1,164/1,164 `ok`, zero NaNs/exceptions, 0.046492837 s wall time,
and 98,260 KiB peak RSS. Its Tg/Tnwb/WBGT ranges were `[-273.1494,53.5274]`, `[-50.1333,30.1013]`, and
`[-88.0139,34.5466]°C`.

The raw-helper full screen returned 102,723/102,723 `ok`, zero NaNs/exceptions, no retries/splits, 5.166650737 s total adapter
wall time, 1.327878666 s direct-call time, 1.312784449 s diagnostic-call time, and 341,356 KiB peak RSS. Full ranges:

| Component | Minimum °C | Maximum °C |
|---|---:|---:|
| WBGT | -95.676766 | 40.895899 |
| Tg | -273.149404 | 70.386637 |
| Tnwb | -52.093471 | 34.226517 |

### Documentation-audited screen

The upstream notebook, unlike the README, supplies important runtime policy: after native `coszda`, it performs
`xr.where(czda <= 0, -0.5, czda)` specifically to avoid division by zero. The solver source contains
`cosz**(-1)` terms even when direct fraction or solar radiation is zero. Under the preserved `-Ofast` build, passing
raw zero leads to deterministic near-zero-K roots. Applying the documented sentinel while retaining native `fdir`
changes the full ranges to WBGT `[-52.213699,40.895899]°C`, Tg `[-53.061345,70.386637]°C`, and Tnwb
`[-52.093471,34.226517]°C`; the cold minima are associated with real Yakutsk air temperatures.

Every one of the 45,910 raw `Tg < -200°C` rows has `coszda == 0`; the documented sentinel removes all 45,910.
This is primarily an all-location night policy issue, not a polar-location effect:

| Regime | Rows | Raw `Tg<-200°C` | Raw WBGT MAE vs Argonne °C | Documented MAE °C | Documented P99 abs °C | Documented max abs °C |
|---|---:|---:|---:|---:|---:|---:|
| daylight, `coszda>0` | 53,199 | 0 | 0.3085 | 0.3085 | 2.4458 | 10.3472 |
| night, zero solar | 48,951 | 45,337 | 53.6960 | 0.0161 | 0.1010 | 0.3267 |
| positive solar, `coszda=0` | 573 | 573 | 57.8090 | 0.2029 | 2.4121 | 8.7899 |

Twelve-location breakdown:

| Location | Rows | Night rows | Positive-solar `coszda=0` | Raw `Tg<-200°C` | Documented WBGT MAE °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|---:|
| Darwin | 8,760 | 4,267 | 73 | 4,021 | 0.1369 | 1.3484 | 3.9644 |
| Houston | 7,982 | 3,498 | 45 | 3,288 | 0.1747 | 1.8627 | 5.4902 |
| Johannesburg | 8,651 | 4,150 | 72 | 3,924 | 0.2152 | 2.6245 | 10.3472 |
| Manaus | 8,758 | 4,307 | 29 | 4,013 | 0.1341 | 1.2923 | 4.1899 |
| New Delhi | 8,750 | 4,224 | 76 | 3,992 | 0.1520 | 1.9151 | 6.3646 |
| Ouagadougou | 8,758 | 4,262 | 0 | 4,013 | 0.1609 | 1.6269 | 3.4548 |
| Phoenix | 8,759 | 4,172 | 89 | 3,999 | 0.2442 | 2.5618 | 5.6014 |
| Seville | 8,288 | 3,781 | 71 | 3,546 | 0.1982 | 2.1271 | 4.2750 |
| Shanghai | 8,571 | 4,085 | 55 | 3,828 | 0.1340 | 1.5035 | 5.5301 |
| Singapore | 8,760 | 4,343 | 0 | 4,015 | 0.0918 | 0.7368 | 1.8976 |
| Sydney | 8,757 | 4,304 | 50 | 4,026 | 0.1588 | 1.8392 | 5.6514 |
| Yakutsk | 7,929 | 3,558 | 13 | 3,245 | 0.2299 | 2.3505 | 5.1226 |

Yakutsk has the fewest raw extremes and only 13 positive-solar zero-cosine rows. The raw artifact is therefore not
concentrated at the polar-most site. The distinct 70°N `-Ofast` polar-day defect was demonstrated only by the
synthetic probe and is separate from this NASA breakdown.

Against Argonne, documented-sentinel/native-fdir component metrics are:

| Component | Comparable | Mean signed Δ °C | MAE °C | Median abs °C | P95 abs °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|---:|
| WBGT | 102,722 | 0.1311 | 0.1686 | 0.0315 | 0.6264 | 1.8769 | 10.3472 |
| Tg | 102,722 | 0.3768 | 0.5123 | 0.0877 | 2.1102 | 6.2143 | 27.2013 |
| Tnwb | 102,722 | 0.0797 | 0.1019 | 0.0263 | 0.3381 | 0.9591 | 7.0099 |

Using the supplied NASA direct fraction instead of native `fdir` changes WBGT by MAE `0.0965°C`, P99 `1.1083°C`,
and maximum `24.8367°C`. One Phoenix transition row with `coszda=0.000013` then returns `Tg=-273.15°C` because the
input direct fraction remains positive while the native `fdir` correctly zeros it from `cosza`. The recommended
qualification adapter therefore retains the plan's native `fdir` policy.

### Corrected retained implementation comparison

All seven retained result manifests and Parquet hashes were reverified before one-to-one joins. Documented-sentinel/
native-fdir WBGT metrics:

| Comparator | Comparable | Mean signed Δ °C | MAE °C | Median abs °C | P95 abs °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|---:|
| heatstress | 102,723 | -0.7541 | 1.0308 | 0.1658 | 4.8373 | 7.7053 | 15.2088 |
| heatstress-r | 102,723 | -0.0494 | 0.2697 | 0.0586 | 1.1416 | 3.6000 | 9.8425 |
| heatstress-jl | 102,180 | 0.1872 | 0.2205 | 0.0604 | 0.8023 | 1.8435 | 10.1823 |
| argonne-liljegren-c | 102,722 | 0.1311 | 0.1686 | 0.0315 | 0.6264 | 1.8769 | 10.3472 |
| thermofeel | 102,723 | 0.0335 | 0.1117 | 0.0120 | 0.4466 | 1.4290 | 13.3848 |
| kwodzicki-pywbgt | 102,723 | 0.1595 | 0.2150 | 0.0526 | 0.9241 | 2.4440 | 13.8654 |
| meteor | 102,723 | 0.3477 | 0.4625 | 0.1622 | 1.7711 | 3.0901 | 14.0381 |

The corrected target remains materially distinct: Argonne WBGT, Tg, and Tnwb do not satisfy the P99 ≤0.1°C and
maximum ≤0.5°C thresholds, and the one unique status acceptance remains.

### Raw no-sentinel comparison retained for audit

The original plan-mandated raw-helper WBGT metrics are retained to show the adapter artifact:

| Comparator | Comparable | Mean signed Δ °C | MAE °C | Median abs °C | P95 abs °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|---:|
| heatstress | 102,723 | -26.6596 | 26.9187 | 4.7032 | 60.1263 | 60.6400 | 67.3854 |
| heatstress-r | 102,723 | -25.9548 | 26.1465 | 1.0915 | 60.1034 | 60.5709 | 64.5985 |
| heatstress-jl | 102,180 | -25.6826 | 26.0771 | 0.7669 | 60.0925 | 60.5405 | 61.7525 |
| argonne-liljegren-c | 102,722 | -25.7740 | 26.0699 | 0.5904 | 60.0995 | 60.5531 | 65.5728 |
| thermofeel | 102,723 | -25.8720 | 26.0148 | 0.4264 | 60.0991 | 60.5534 | 61.7687 |
| kwodzicki-pywbgt | 102,723 | -25.7460 | 26.1199 | 0.8655 | 60.1040 | 60.5500 | 61.7513 |
| meteor | 102,723 | -25.5577 | 26.3450 | 1.7210 | 60.1207 | 60.6231 | 62.0954 |

Argonne component metrics:

| Component | Comparable | Mean signed Δ °C | MAE °C | Median abs °C | P95 abs °C | P99 abs °C | Max abs °C |
|---|---:|---:|---:|---:|---:|---:|---:|
| WBGT | 102,722 | -25.7740 | 26.0699 | 0.5904 | 60.0995 | 60.5531 | 65.5728 |
| Tg | 102,722 | -129.1488 | 130.0193 | 1.9756 | 300.4570 | 302.7240 | 308.8310 |
| Tnwb | 102,722 | 0.0797 | 0.1019 | 0.0263 | 0.3381 | 0.9591 | 7.0099 |

Status overlap with Argonne is 102,722 `ok|ok` rows and one `Kong=ok|Argonne=invalid-input` row in both paths. Kong
therefore has one unique status acceptance. Classification changes are omitted because the retained run has no
risk-class artifact.

Verified retained manifest and `results.parquet` SHA-256 values:

| Target | Parquet bytes | Parquet SHA-256 | Result-manifest SHA-256 |
|---|---:|---|---|
| heatstress | 2,406,423 | `6b493197e823a703290c7f0c10e6327e967b564a5ccb5d7aafee418b92cbc52f` | `dc72c7bc7cdfced39b8639a136931f2e16070b601d41d939f81ae081027c16f1` |
| heatstress-r | 2,570,499 | `9d0224a2b5f9bf4629c5f3c6c5afd9316faab6c864c8493ae82f29b91a80dbfb` | `8ee07f31486399f0d9b6b48898bfa006c0d074cb01df5647733c4e24a1d55b6f` |
| heatstress-jl | 2,241,235 | `ac0e33f75bf952eca2de8ae293bb7570529ab3c9312b21642f23349fd3c146c5` | `3adcd0233de3b6e04acc65db63e3ea5551ce7c1e653756337e91a39467666c88` |
| argonne-liljegren-c | 1,680,366 | `cf9b526b93127e3b84903330ac9ba2a6c538f00611e55eb42d5e87dec37af19d` | `a1b79b1a08764b3cdb234e2931be6902f9eb7cbd81fee38d7c32d9fb71a81d97` |
| thermofeel | 2,553,427 | `74e021593d2dc744c62c58fd723cafccf0af27e648cefcda097cf4cf2acbe6c1` | `083305b5ce155c60e2887417152829ee77f80c9f3fb8cad9f9998b7d46bfe4bc` |
| kwodzicki-pywbgt | 1,403,774 | `c6d9597190abb7305660043a66eb983142a542e22b7283663c05d8ad585bf293` | `fde3fcc5314b7cb904b6cbfdc78d762e8e5a96b08d5fbd260e8b1a6ac5621eb4` |
| meteor | 2,098,853 | `21006d550d4ce95ec2d2c6a8b693a7d267dc39459fac000b61514e1e90d37167` | `a02791d2b3f0a60100e4e2beac4dcef03cd3f052971e753b4625e21cc09763a0` |

## Full-output retention

Run ID: `20260901-v1`.

| Artifact | Bytes | SHA-256 |
|---|---:|---|
| `.hsb/qualifications/kong-huber-pywbgt/20260901-v1/full/results.csv` | 26,807,123 | `7ebea079c2c7f9e92a398f32a67e51d585b0b9c60fc0f969d08e4f7339d31104` |
| `.hsb/qualifications/kong-huber-pywbgt/20260901-v1/full/metadata.json` | 374 | `820563cdf01b826f90fcc5694c4d8a8e43ba8bbde03d39f78767c747f17c7754` |
| `.hsb/qualifications/kong-huber-pywbgt/20260901-v1/diagnostics/sentinel-native/results.csv` | 26,720,159 | `97035c436fb05123407dc7fef25faa33d179887381ad719727be208555271c6d` |
| `.hsb/qualifications/kong-huber-pywbgt/20260901-v1/diagnostics/sentinel-native/metadata.json` | 450 | `308387442a296d94889c825e536324d5fe14fd5bf1cb76807544d31e35726a90` |

The full-screen rows remain untracked under `.hsb`; small fixtures, outputs, comparisons, manifests, and all build/run
logs are tracked under this qualification directory.

## Production integration (implemented after qualification)

The unique target ID is `kong-huber-pywbgt`. Its recipe fetches and verifies the frozen commit/tree, builds with the
historical pins and wrapper, and installs the pinned runtime-only dependencies. It never copies upstream `.c`/`.so`
files.

The internal adapter uses the existing native-base projection with no canonical schema change. It derives RH with the HSB
Bolton transformation; converts units; partitions by exact location or exact timestamp, whichever requires fewer bounded
native calls; passes unshifted interval midpoints and `interval=1.0`;
preserve native sub-hour truncation; ignore canonical `direct_fraction`; compute native cosines/fdir; retain raw
`coszda` as evidence but pass `where(coszda <= 0, -0.5, coszda)` to `fdir` and the solvers; normalize contiguous
float64 3-D shapes; use `is2mwind=False` for 10 m NASA forcing; and restore row order. Capability metadata must flag
the demonstrated `-Ofast` true-polar limitation rather than claiming unrestricted polar-day support.

The qualification exercised retry/split subprocess isolation, but production execution now uses the HSB shard container
as its failure boundary. Validated rows run directly in one interpreter, partitioned by whichever exact axis minimizes
bounded native-array calls (location or timestamp), with original-order restoration. This removes
per-block interpreter and NPZ overhead without changing any numerical input, native call, or output. Capability metadata
declares native-base temperature/dew point/wind/solar/pressure/timestamp/location, 10 m wind support, native solar
geometry, one-hour timestamp truncation, float64 output, components, and CC BY-NC-SA 4.0 notice.

Post-qualification adapter-v2 verification retained byte-identical 24-row fixture results across the old subprocess and
new in-process paths. Adapter v3 additionally removes the redundant direct-WBGT call from comparison and decomposition:
those purposes call Tg and Tnwb once and use the exact target-defined composition, while performance retains the public
`WBGT_Liljegren` path. A 1,000,000-row NASA-shaped benchmark completed five measured rounds with all rows `ok`: mean
native compute fell from 39.822451196 s to 18.907839374 s (2.106x), and throughput rose from 25,111 to 52,888 rows/s.
An ERA5-shaped synthetic shard of 43,981 cells by 24 timestamps completed as 24 timestamp-vector native calls in 1.566 s
with all 1,055,544 rows finite. This synthetic scalability probe does not qualify ERA5 forcing; ERA5 remains explicitly
untested in `versions.yaml` and retains the normal `TARGET_COMBINATION_UNTESTED` warning.

Tests cover source identity, wrapper flags, adapter solar/wind policy, target-scoped configuration, decomposition
evidence, catalogue coverage, and exact-location order preservation; the qualification harness retains the broader
imports/symbols, dtype/shape/squeeze, deterministic rebuild,
solar bounds plus polar/night regressions, wind-height dispatch, Bolton/unit projection, component composition,
subprocess-isolation, fixture, solar, and polar probes. A production-image smoke run completed all 102,723 retained
NASA POWER rows with zero WBGT/Tg/Tnwb difference from the qualified documented-sentinel output. Attribution and the
separate redistribution/licensing-review requirement remain mandatory.

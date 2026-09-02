# Kong-Huber PyWBGT target notice

The evaluated target is QINQINKONG/PyWBGT v1.0.0, commit
`b40942b66184e20efbcdc267d672aed009390956`, by Qinqin Kong and Matthew
Huber. Upstream declares CC BY-NC-SA 4.0. The target image is derived from
the exact upstream Cython sources but is not approved for redistribution.
A separate licensing and redistribution review is required before publishing
the source, generated extensions, or image.

HeatStressBench does not vendor upstream source or generated C/shared-object
files. Target preparation fetches and verifies the exact Git commit and tree.
The HSB-owned build wrapper changes only the compiler OpenMP spelling from
Intel `-qopenmp` to GCC `-fopenmp`; it preserves `-Ofast`, `libm`, macros,
module names, and all numerical source.

Known upstream behavior is intentionally preserved: `-Ofast` finite-math
assumptions can defeat the explicit NaN polar-day branch in `coszenith.pyx`.
HSB does not patch the numerical target, substitute solar geometry, reject
polar rows, or invoke another implementation as fallback.

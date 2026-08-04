"""Common dataset-bundle views for built-in providers."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app.data.bundle import DatasetBundle
from heatstressbench.app.data.generator_n.bundle import verify_bundle
from heatstressbench.app.data.nasa_power import verify_nasa_power_bundle


def generator_n_bundle(root: Path) -> DatasetBundle:
    summary = verify_bundle(root)
    return DatasetBundle(
        root.resolve(),
        f"sha256:{summary.workload_sha256}",
        "hsb-wbgt-input-v1",
        "generated",
        summary.row_count,
        0,
        {
            "data": root.resolve() / "workload.csv",
            "row-digests": root.resolve() / "row-digests.csv",
        },
    )


def nasa_power_bundle(root: Path) -> DatasetBundle:
    summary = verify_nasa_power_bundle(root)
    return DatasetBundle(
        root.resolve(),
        f"sha256:{summary.manifest_sha256}",
        "hsb-wbgt-realistic-input-v1",
        "model-derived",
        summary.row_count,
        summary.rejected_row_count,
        {
            "data": root.resolve() / "workload.csv",
            "rejections": root.resolve() / "rejections.csv",
        },
    )

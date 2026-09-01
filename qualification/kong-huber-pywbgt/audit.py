"""Audit raw and documented-adapter NASA POWER qualification variants."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

COMPONENTS = ("wbgt", "tg", "tnwb")
VARIANTS = ("raw", "sentinel_native", "sentinel_input", "raw_input")


def metrics(target: pd.Series, comparator: pd.Series) -> dict[str, float | int]:
    difference = target.to_numpy(dtype=np.float64) - comparator.to_numpy(dtype=np.float64)
    absolute = np.abs(difference)
    return {
        "comparable_rows": len(absolute),
        "mae_c": float(absolute.mean()),
        "maximum_absolute_difference_c": float(absolute.max()),
        "mean_signed_difference_c": float(difference.mean()),
        "median_absolute_difference_c": float(np.median(absolute)),
        "p95_absolute_difference_c": float(np.quantile(absolute, 0.95)),
        "p99_absolute_difference_c": float(np.quantile(absolute, 0.99)),
    }


def load_variant(path: Path, name: str, include_forcing: bool) -> pd.DataFrame:
    frame = pd.read_csv(path)
    if len(frame) != 102723 or frame.row_id.nunique() != len(frame):
        raise SystemExit(f"{name} row identity differs")
    columns = ["row_id", *(f"{component}_c" for component in COMPONENTS), "kong_fdir"]
    if include_forcing:
        columns.extend(
            (
                "air_temperature_c",
                "solar_radiation_w_m2",
                "timestamp_utc",
                "direct_fraction",
                "cosza",
                "coszda",
            )
        )
    return frame[columns].rename(
        columns={
            **{f"{component}_c": f"{component}_c_{name}" for component in COMPONENTS},
            "kong_fdir": f"kong_fdir_{name}",
        }
    )


def flatten_metrics(prefix: str, values: dict[str, float | int]) -> dict[str, float | int]:
    return {f"{prefix}_{name}": value for name, value in values.items()}


def main() -> None:
    parser = argparse.ArgumentParser()
    for variant in VARIANTS:
        parser.add_argument(variant, type=Path)
    parser.add_argument("row_map", type=Path)
    parser.add_argument("argonne", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("location_csv", type=Path)
    parser.add_argument("regime_csv", type=Path)
    arguments = parser.parse_args()

    frame = load_variant(arguments.raw, "raw", True)
    for variant in VARIANTS[1:]:
        frame = frame.merge(
            load_variant(getattr(arguments, variant), variant, False),
            on="row_id",
            validate="one_to_one",
        )
    row_map = pd.read_csv(arguments.row_map)[["projected_row_id", "location_id"]].rename(
        columns={"projected_row_id": "row_id"}
    )
    argonne = pq.read_table(arguments.argonne).to_pandas()[
        ["row_id", "wbgt_status", *(f"{component}_c" for component in COMPONENTS)]
    ]
    argonne = argonne.rename(
        columns={
            "wbgt_status": "argonne_status",
            **{f"{component}_c": f"{component}_c_argonne" for component in COMPONENTS},
        }
    )
    frame = frame.merge(row_map, on="row_id", validate="one_to_one").merge(
        argonne, on="row_id", validate="one_to_one"
    )
    frame["regime"] = np.select(
        (
            frame.solar_radiation_w_m2 == 0.0,
            frame.coszda == 0.0,
        ),
        ("night-zero-solar", "positive-solar-coszda-zero"),
        default="daylight-coszda-positive",
    )

    location_rows = []
    for location, group in frame.groupby("location_id", sort=True):
        valid = group.argonne_status == "ok"
        record: dict[str, object] = {
            "location_id": location,
            "rows": len(group),
            "night_zero_solar_rows": int((group.solar_radiation_w_m2 == 0.0).sum()),
            "positive_solar_coszda_zero_rows": int(
                ((group.solar_radiation_w_m2 > 0.0) & (group.coszda == 0.0)).sum()
            ),
            "raw_tg_below_minus_200_c_rows": int((group.tg_c_raw < -200.0).sum()),
        }
        for variant in ("raw", "sentinel_native", "sentinel_input"):
            record.update(
                flatten_metrics(
                    f"{variant}_wbgt_vs_argonne",
                    metrics(
                        group.loc[valid, f"wbgt_c_{variant}"],
                        group.loc[valid, "wbgt_c_argonne"],
                    ),
                )
            )
        location_rows.append(record)
    pd.DataFrame(location_rows).to_csv(arguments.location_csv, index=False, lineterminator="\n")

    regime_rows = []
    for regime, group in frame.groupby("regime", sort=True):
        valid = group.argonne_status == "ok"
        record = {
            "regime": regime,
            "rows": len(group),
            "raw_tg_below_minus_200_c_rows": int((group.tg_c_raw < -200.0).sum()),
        }
        for variant in ("raw", "sentinel_native", "sentinel_input"):
            record.update(
                flatten_metrics(
                    f"{variant}_wbgt_vs_argonne",
                    metrics(
                        group.loc[valid, f"wbgt_c_{variant}"],
                        group.loc[valid, "wbgt_c_argonne"],
                    ),
                )
            )
        regime_rows.append(record)
    pd.DataFrame(regime_rows).to_csv(arguments.regime_csv, index=False, lineterminator="\n")

    valid = frame.argonne_status == "ok"
    global_metrics = {
        variant: {
            component: metrics(
                frame.loc[valid, f"{component}_c_{variant}"],
                frame.loc[valid, f"{component}_c_argonne"],
            )
            for component in COMPONENTS
        }
        for variant in VARIANTS
    }
    native_minus_input = frame.wbgt_c_sentinel_native - frame.wbgt_c_sentinel_input
    result = {
        "argonne_status_counts": frame.argonne_status.value_counts().sort_index().to_dict(),
        "documented_sentinel": -0.5,
        "extreme_attribution": {
            "raw_tg_below_minus_200_c_rows": int((frame.tg_c_raw < -200.0).sum()),
            "raw_tg_below_minus_200_c_with_coszda_zero_rows": int(
                ((frame.tg_c_raw < -200.0) & (frame.coszda == 0.0)).sum()
            ),
            "sentinel_native_tg_below_minus_200_c_rows": int(
                (frame.tg_c_sentinel_native < -200.0).sum()
            ),
        },
        "global_metrics_vs_argonne": global_metrics,
        "location_count": int(frame.location_id.nunique()),
        "regime_counts": frame.regime.value_counts().sort_index().to_dict(),
        "row_count": len(frame),
        "sentinel_native_minus_input_wbgt": {
            "mae_c": float(native_minus_input.abs().mean()),
            "maximum_absolute_difference_c": float(native_minus_input.abs().max()),
            "mean_signed_difference_c": float(native_minus_input.mean()),
            "median_absolute_difference_c": float(native_minus_input.abs().median()),
            "p95_absolute_difference_c": float(native_minus_input.abs().quantile(0.95)),
            "p99_absolute_difference_c": float(native_minus_input.abs().quantile(0.99)),
        },
        "variant_ranges_c": {
            variant: {
                component: [
                    float(frame[f"{component}_c_{variant}"].min()),
                    float(frame[f"{component}_c_{variant}"].max()),
                ]
                for component in COMPONENTS
            }
            for variant in VARIANTS
        },
    }
    arguments.output_json.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main()

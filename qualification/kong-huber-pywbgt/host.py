"""Host-side materialization, sampling, validation, and comparison utilities."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from heatstressbench.app.wbgt.realistic import BASE_HEADER, project_realistic_workload

NASA_HEADER = (
    "row_id",
    "location_id",
    "window_id",
    "interval_start_utc",
    "solar_geometry_time_utc",
    "longitude_deg_east",
    "latitude_deg_north",
    "air_temperature_c",
    "dew_point_c",
    "source_relative_humidity_pct",
    "derived_relative_humidity_pct",
    "wind_speed_2m_m_s",
    "wind_speed_10m_m_s",
    "pressure_hpa",
    "ghi_w_m2",
    "dhi_w_m2",
    "direct_horizontal_w_m2",
    "normalized_dhi_w_m2",
    "direct_fraction",
)
TARGETS = (
    "heatstress",
    "heatstress-r",
    "heatstress-jl",
    "liljegren-c",
    "thermofeel",
    "pywbgt",
    "meteor",
)
COMPONENTS = ("wbgt", "tg", "tnwb")


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(8 * 1024 * 1024):
            hasher.update(block)
    return hasher.hexdigest()


def materialize(dataset: Path, output: Path, retained: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    manifest_path = dataset / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="ascii"))
    workload_record = manifest["artifacts"]["workload"]
    workload = dataset / workload_record["path"]
    if (
        workload.stat().st_size != workload_record["bytes"]
        or digest(workload) != workload_record["sha256"]
    ):
        raise SystemExit("NASA POWER normalized workload digest differs")
    partitions = [item for item in manifest["partitions"] if item["id"] == "2025"]
    if len(partitions) != 1:
        raise SystemExit("NASA POWER 2025 partition is unavailable")
    partition = partitions[0]
    if partition["candidate_rows"] != 105120 or partition["executable_rows"] != 102723:
        raise SystemExit("NASA POWER 2025 counts differ")
    bounds = partition["ranges"]["workload"]
    source = output / "nasa-power-2025-source.csv"
    with workload.open("rb") as input_stream, source.open("xb") as output_stream:
        output_stream.write((",".join(NASA_HEADER) + "\n").encode("ascii"))
        input_stream.seek(bounds["byte_start"])
        remaining = bounds["byte_end"] - bounds["byte_start"]
        while remaining:
            line = input_stream.readline()
            if not line or len(line) > remaining or not line.endswith(b"\n"):
                raise SystemExit("NASA POWER partition range is not line-aligned")
            output_stream.write(line)
            remaining -= len(line)
    projected = project_realistic_workload(
        source,
        output / "nasa-power-2025-native-base-10m.csv",
        output / "nasa-power-2025-row-map.csv",
        "liljegren-c",
        wind_height_m=10,
    )
    retained_manifest = json.loads(
        (retained / "liljegren-c" / "result-manifest.json").read_text(encoding="ascii")
    )
    if (
        projected.row_count != 102723
        or projected.input_sha256 != retained_manifest["workload_sha256"]
    ):
        raise SystemExit("materialized forcing does not match retained comparator forcing")
    evidence = {
        "candidate_rows": partition["candidate_rows"],
        "dataset_manifest_sha256": digest(manifest_path),
        "executable_rows": partition["executable_rows"],
        "projected_sha256": projected.input_sha256,
        "rejected_rows": partition["rejected_rows"],
        "row_map_sha256": projected.row_map_sha256,
        "source_workload_sha256": workload_record["sha256"],
    }
    (output / "materialization.json").write_text(
        json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )


def _rh(frame: pd.DataFrame) -> pd.Series:
    air = frame.air_temperature_c.to_numpy(dtype=np.float64)
    dew = frame.dew_point_c.to_numpy(dtype=np.float64)
    return pd.Series(
        np.clip(
            100.0 * np.exp(17.67 * dew / (dew + 243.5)) / np.exp(17.67 * air / (air + 243.5)),
            0.0,
            100.0,
        ),
        index=frame.index,
    )


def sample(workload: Path, row_map: Path, output: Path, metadata: Path) -> None:
    frame = pd.read_csv(workload)
    mapping = pd.read_csv(row_map)
    if (
        len(frame) != 102723
        or len(mapping) != len(frame)
        or not frame.row_id.equals(mapping.projected_row_id)
    ):
        raise SystemExit("NASA POWER workload and row map differ")
    frame["location_id"] = mapping.location_id
    frame["relative_humidity_percent"] = _rh(frame)
    selected: set[int] = set()
    per_location: dict[str, int] = {}
    for location, group in frame.groupby("location_id", sort=True):
        categorized = group.copy()
        for source, target in (
            ("air_temperature_c", "temperature_bin"),
            ("relative_humidity_percent", "humidity_bin"),
            ("wind_speed_m_s", "wind_bin"),
        ):
            categorized[target] = pd.qcut(categorized[source].rank(method="first"), 3, labels=False)
        solar = categorized.solar_radiation_w_m2
        categorized["solar_bin"] = np.select(
            [solar <= 0.0, solar <= 200.0, solar <= 600.0], [0, 1, 2], default=3
        )
        representatives = (
            categorized.sort_values("row_id")
            .groupby(["temperature_bin", "humidity_bin", "wind_bin", "solar_bin"], sort=True)
            .head(1)
        )
        indices = set(int(index) for index in representatives.index)
        indices.add(int(group.pressure_hpa.idxmin()))
        indices.add(int(group.pressure_hpa.idxmax()))
        positive = group[group.solar_radiation_w_m2 > 0]
        if not positive.empty:
            indices.add(int(positive.solar_radiation_w_m2.idxmin()))
        night = group[group.solar_radiation_w_m2 == 0]
        if not night.empty:
            indices.add(int(night.index[0]))
        selected.update(indices)
        per_location[str(location)] = len(indices)
    sampled = frame.loc[sorted(selected), list(BASE_HEADER)]
    sampled.to_csv(output, index=False, lineterminator="\n")
    metadata.write_text(
        json.dumps(
            {
                "full_rows": len(frame),
                "per_location": per_location,
                "sample_rows": len(sampled),
                "sample_sha256": digest(output),
                "strategy": "location x T-tertile x RH-tertile x wind-tertile x solar-regime; plus pressure extrema and transition anchors",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="ascii",
    )


def _summary(target: np.ndarray, comparator: np.ndarray) -> dict[str, float | int]:
    differences = target - comparator
    absolute = np.abs(differences)
    return {
        "comparable_rows": int(absolute.size),
        "mae_c": float(absolute.mean()),
        "maximum_absolute_difference_c": float(absolute.max()),
        "mean_signed_difference_c": float(differences.mean()),
        "median_absolute_difference_c": float(np.median(absolute)),
        "p95_absolute_difference_c": float(np.quantile(absolute, 0.95)),
        "p99_absolute_difference_c": float(np.quantile(absolute, 0.99)),
    }


def _verify_retained(target_root: Path) -> pd.DataFrame:
    manifest = json.loads((target_root / "result-manifest.json").read_text(encoding="ascii"))
    result = target_root / "results.parquet"
    artifact = manifest["artifacts"][0]
    if (
        artifact["path"] != "results.parquet"
        or result.stat().st_size != artifact["size_bytes"]
        or digest(result) != artifact["sha256"]
        or manifest["result_rows"] != 102723
    ):
        raise SystemExit(f"retained comparator artifact differs: {target_root.name}")
    return pq.read_table(result).to_pandas()


def compare(kong_path: Path, retained: Path, output: Path) -> None:
    kong = pd.read_csv(kong_path)
    if len(kong) != 102723 or kong.row_id.nunique() != len(kong):
        raise SystemExit("Kong full-screen output identity differs")
    ranges = {}
    for component in COMPONENTS:
        values = kong.loc[kong.status == "ok", f"{component}_c"]
        ranges[component] = {
            "maximum_c": float(values.max()),
            "minimum_c": float(values.min()),
        }
    comparisons: dict[str, object] = {}
    flat_rows = []
    for target_name in TARGETS:
        comparator = _verify_retained(retained / target_name)
        merged = kong.merge(
            comparator,
            on="row_id",
            how="outer",
            validate="one_to_one",
            suffixes=("_kong", "_comparator"),
        )
        if len(merged) != 102723:
            raise SystemExit(f"retained row identities differ: {target_name}")
        component_metrics = {}
        for component in COMPONENTS:
            comparator_status = merged[f"{component}_status"]
            mask = (merged.status == "ok") & (comparator_status == "ok")
            metrics = _summary(
                merged.loc[mask, f"{component}_c_kong"].to_numpy(dtype=np.float64),
                merged.loc[mask, f"{component}_c_comparator"].to_numpy(dtype=np.float64),
            )
            component_metrics[component] = metrics
            flat_rows.append({"target": target_name, "component": component, **metrics})
        status_pairs = Counter(
            zip(  # noqa: B905 - host runs on HSB's Python version
                merged.status.astype(str), merged.wbgt_status.astype(str)
            )
        )
        comparisons[target_name] = {
            "components": component_metrics,
            "status_pairs": {
                f"kong={left}|comparator={right}": count
                for (left, right), count in sorted(status_pairs.items())
            },
        }
    argonne = comparisons["liljegren-c"]
    assert isinstance(argonne, dict)
    components = argonne["components"]
    assert isinstance(components, dict)
    threshold_match = all(
        component["p99_absolute_difference_c"] <= 0.1
        and component["maximum_absolute_difference_c"] <= 0.5
        for component in components.values()
    )
    pairs = argonne["status_pairs"]
    assert isinstance(pairs, dict)
    status_match = set(pairs) <= {"kong=ok|comparator=ok"}
    result = {
        "comparisons": comparisons,
        "empirically_redundant_with_argonne": bool(threshold_match and status_match),
        "kong_ranges": ranges,
        "kong_status_counts": dict(sorted(Counter(kong.status.astype(str)).items())),
        "row_count": len(kong),
    }
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="ascii")
    pd.DataFrame(flat_rows).to_csv(output.with_suffix(".csv"), index=False, lineterminator="\n")


def fixture_compare(kong_path: Path, argonne_path: Path, output: Path) -> None:
    kong = pd.read_csv(kong_path)
    argonne = pd.read_csv(argonne_path)
    merged = kong.merge(argonne, on="row_id", validate="one_to_one", suffixes=("_kong", "_argonne"))
    composition = np.abs(merged.wbgt_c_kong - merged.composed_wbgt_c)
    comparisons = {}
    for component in COMPONENTS:
        left = merged[f"{component}_c_kong"].to_numpy(dtype=np.float64)
        right = merged[f"{component}_c_argonne"].to_numpy(dtype=np.float64)
        comparisons[component] = _summary(left, right)
    output.write_text(
        json.dumps(
            {
                "argonne_comparison": comparisons,
                "composition_atol_k": 1e-10,
                "composition_max_absolute_difference_k": float(composition.max()),
                "composition_pass": bool(np.allclose(composition, 0.0, rtol=1e-12, atol=1e-10)),
                "rows": len(merged),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="ascii",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    materialize_parser = subparsers.add_parser("materialize")
    materialize_parser.add_argument("dataset", type=Path)
    materialize_parser.add_argument("output", type=Path)
    materialize_parser.add_argument("retained", type=Path)
    sample_parser = subparsers.add_parser("sample")
    sample_parser.add_argument("workload", type=Path)
    sample_parser.add_argument("row_map", type=Path)
    sample_parser.add_argument("output", type=Path)
    sample_parser.add_argument("metadata", type=Path)
    compare_parser = subparsers.add_parser("compare")
    compare_parser.add_argument("kong", type=Path)
    compare_parser.add_argument("retained", type=Path)
    compare_parser.add_argument("output", type=Path)
    fixture_parser = subparsers.add_parser("fixture-compare")
    fixture_parser.add_argument("kong", type=Path)
    fixture_parser.add_argument("argonne", type=Path)
    fixture_parser.add_argument("output", type=Path)
    arguments = parser.parse_args()
    if arguments.command == "materialize":
        materialize(arguments.dataset, arguments.output, arguments.retained)
    elif arguments.command == "sample":
        sample(arguments.workload, arguments.row_map, arguments.output, arguments.metadata)
    elif arguments.command == "compare":
        compare(arguments.kong, arguments.retained, arguments.output)
    else:
        fixture_compare(arguments.kong, arguments.argonne, arguments.output)


if __name__ == "__main__":
    main()

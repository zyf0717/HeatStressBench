"""Run-purpose, invocation, and artifact contracts for run-contract 8.0."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

RunPurpose = Literal["comparison", "decomposition", "performance"]

COMPARISON_RESULT_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "wbgt_status",
    "wbgt_c",
    "tg_status",
    "tg_c",
    "tnwb_status",
    "tnwb_c",
)
PERFORMANCE_TRANSPORT_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "wbgt_status",
    "wbgt_c",
)
DECOMPOSITION_EVIDENCE_HEADER = (
    *COMPARISON_RESULT_HEADER,
    "relative_humidity_percent",
    "air_vapour_pressure_hpa",
    "cosine_solar_zenith",
    "effective_solar_radiation_w_m2",
    "effective_direct_fraction",
    "effective_wind_speed_m_s",
    "effective_pressure_hpa",
    "atmospheric_emissivity",
    "wet_bulb_saturation_vapour_pressure_hpa",
)

COMPARISON_RESULT_SCHEMA_ID = "hsb-wbgt-comparison-results-csv-v3"
COMPARISON_PARQUET_FLOAT32_SCHEMA_ID = "hsb-wbgt-comparison-results-parquet-float32-v1"
COMPARISON_PARQUET_FLOAT64_SCHEMA_ID = "hsb-wbgt-comparison-results-parquet-float64-v1"
DECOMPOSITION_EVIDENCE_SCHEMA_ID = "hsb-wbgt-decomposition-evidence-csv-v3"
PERFORMANCE_REPORT_SCHEMA_ID = "hsb-wbgt-performance-report-json-v1"
PERFORMANCE_TRANSPORT_SCHEMA_ID = "hsb-wbgt-performance-transport-csv-v1"
PERFORMANCE_OBSERVATIONS_SCHEMA_ID = "hsb-wbgt-performance-observations-csv-v1"


@dataclass(frozen=True, slots=True)
class PurposeContract:
    id: RunPurpose
    adapter_output: str
    adapter_schema_id: str
    artifact_output: str
    artifact_schema_id: str
    artifact_role: str
    scheduler: str
    timing: str
    row_scale: bool
    intrinsic_analysis: str | None = None


PURPOSE_CONTRACTS: dict[RunPurpose, PurposeContract] = {
    "comparison": PurposeContract(
        "comparison",
        "results.csv",
        COMPARISON_RESULT_SCHEMA_ID,
        "results.csv",
        COMPARISON_RESULT_SCHEMA_ID,
        "results",
        "shard-affine",
        "operational-only",
        True,
    ),
    "decomposition": PurposeContract(
        "decomposition",
        "evidence.csv",
        DECOMPOSITION_EVIDENCE_SCHEMA_ID,
        "evidence.csv",
        DECOMPOSITION_EVIDENCE_SCHEMA_ID,
        "evidence",
        "shard-affine",
        "operational-only",
        True,
        "decomposition",
    ),
    "performance": PurposeContract(
        "performance",
        "results.csv",
        PERFORMANCE_TRANSPORT_SCHEMA_ID,
        "performance-report.json",
        PERFORMANCE_REPORT_SCHEMA_ID,
        "performance-report",
        "cyclic-target-order",
        "native-compute",
        False,
    ),
}


def purpose_contract(value: object) -> PurposeContract:
    if not isinstance(value, str) or value not in PURPOSE_CONTRACTS:
        raise ValueError(f"unsupported run purpose: {value!r}")
    return PURPOSE_CONTRACTS[value]  # type: ignore[index]

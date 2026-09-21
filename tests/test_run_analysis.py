from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from heatstressbench.app.analysis.decomposition_components import load_decomposition_run
from heatstressbench.app.analysis.pairwise import (
    analyze_run,
    default_analysis_output,
    write_pairwise_analysis,
)
from heatstressbench.app.cli import main
from heatstressbench.app.contracts import (
    COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
    DECOMPOSITION_EVIDENCE_HEADER,
    DECOMPOSITION_EVIDENCE_SCHEMA_ID,
)
from heatstressbench.app.run import lifecycle
from heatstressbench.app.run import state as run_state
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import RunError
from heatstressbench.framework.records import canonical_json

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

SCHEMA = pa.schema(
    [
        pa.field("cycle_ordinal", pa.uint32(), nullable=False),
        pa.field("row_id", pa.string(), nullable=False),
        pa.field("row_ordinal", pa.uint32(), nullable=False),
        pa.field("wbgt_status", pa.string(), nullable=False),
        pa.field("wbgt_c", pa.float32(), nullable=True),
        pa.field("tg_status", pa.string(), nullable=False),
        pa.field("tg_c", pa.float32(), nullable=True),
        pa.field("tnwb_status", pa.string(), nullable=False),
        pa.field("tnwb_c", pa.float32(), nullable=True),
    ]
)


def _write_state(root: Path, run_id: str, units: dict[str, dict[str, object]]) -> None:
    run_state.initialize(root, run_id)

    def complete(value: dict[str, object]) -> None:
        value["phase"] = "analyzing"
        execution = value["execution"]
        verification = value["verification"]
        assert isinstance(execution, dict) and isinstance(verification, dict)
        execution["status"] = "succeeded"
        verification.update({"completed_at_utc": "2025-01-01T00:10:00Z", "status": "succeeded"})

    run_state.update_run_state(root, complete)
    for key, value in units.items():
        shard_id, target_id = key.rsplit("::", 1)
        value.update(
            {
                "failure": None,
                "manifest_type": "run-state",
                "manifest_version": "9.0",
                "projection": {},
                "shard_id": shard_id,
                "target_id": target_id,
                "verification": {"status": "succeeded"},
            }
        )
        run_state.write_unit(root, key, value)


OFFSETS = {
    "heatmetrics": 2.5,
    "heatstress": 0.0,
    "heatstress-r": 0.5,
    "heatstress-jl": 0.25,
    "argonne-liljegren-c": 1.0,
    "mdljts-wbgt": 0.75,
    "thermofeel": -0.5,
    "kwodzicki-pywbgt": 1.5,
    "lwbgt": 1.25,
    "kong-huber-pywbgt": 2.0,
    "meteor": 2.0,
}


def test_decomposition_analysis_is_intrinsic_when_pairwise_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = {
        "dataset": {"schema_id": "hsb-wbgt-decomposition-sweep-v2"},
        "purpose": "decomposition",
    }
    monkeypatch.setattr(lifecycle, "analyze_decomposition", lambda root: root)
    monkeypatch.setattr(
        lifecycle,
        "write_decomposition_analysis",
        lambda analysis, output, **_kwargs: {"output": str(output), "run": str(analysis)},
    )
    monkeypatch.setattr(
        lifecycle,
        "analyze_run",
        lambda _root: pytest.fail("generic pairwise analysis was not requested"),
    )

    analyses = lifecycle.run_analyses(tmp_path, run, pairwise=False, overwrite=False)

    assert set(analyses) == {"decomposition"}
    assert (
        Path(analyses["decomposition"]["output"])
        == tmp_path.resolve() / "analysis" / "decomposition"
    )


def _write_result(
    directory: Path,
    target: str,
    indices: list[int],
    *,
    cycles: int = 1,
    changed_row_id: bool = False,
    bad_status_value: bool = False,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    expanded = indices * cycles
    cycle_ordinals = [cycle for cycle in range(1, cycles + 1) for _ in indices]
    statuses = ["ok"] * len(expanded)
    values: list[float | None] = [float(index) + OFFSETS[target] for index in expanded]
    for cycle in range(cycles):
        if target == "argonne-liljegren-c" and 1 in indices:
            local = cycle * len(indices) + indices.index(1)
            statuses[local] = "non-convergent"
            values[local] = None
        if target == "kwodzicki-pywbgt" and 2 in indices:
            local = cycle * len(indices) + indices.index(2)
            statuses[local] = "non-convergent"
            values[local] = None
    if bad_status_value and target == "heatstress":
        statuses[0] = "non-convergent"
    row_ids = [f"row-{index:03d}" for index in expanded]
    if changed_row_id:
        row_ids[0] = "different-row"
    table = pa.Table.from_pydict(
        {
            "cycle_ordinal": cycle_ordinals,
            "row_id": row_ids,
            "row_ordinal": list(range(1, len(indices) + 1)) * cycles,
            "wbgt_status": statuses,
            "wbgt_c": values,
            "tg_status": statuses,
            "tg_c": values,
            "tnwb_status": statuses,
            "tnwb_c": values,
        },
        schema=SCHEMA,
    )
    pq.write_table(
        table,
        directory / "results.parquet",
        compression="zstd",
        use_dictionary=["wbgt_status", "tg_status", "tnwb_status"],
        use_byte_stream_split=["wbgt_c", "tg_c", "tnwb_c"],
    )
    (directory / "result-manifest.json").write_bytes(
        canonical_json(
            {
                "format_version": 5,
                "parquet": {
                    "float_encoding": "byte_stream_split",
                    "float_type": "float32",
                },
                "result_rows": len(expanded),
                "results_schema_id": COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
                "target_id": target,
            }
        )
    )


def _run(tmp_path: Path, *, cycles: int = 1) -> Path:
    root = tmp_path / ".hsb" / "runs" / "sample"
    shards = []
    units = {}
    for ordinal, indices in enumerate((list(range(6)), list(range(6, 12))), 1):
        shard_id = f"2025-01-01-{ordinal:04d}"
        shards.append(
            {
                "candidate_rows": len(indices),
                "date": "2025-01-01",
                "id": shard_id,
                "ordinal": ordinal,
            }
        )
        for target in TARGETS:
            _write_result(
                root / "results" / "2025-01-01" / f"{ordinal:04d}" / target,
                target,
                indices,
                cycles=cycles,
            )
            units[f"{shard_id}::{target}"] = {
                "attempts": [{"measurement": {"duration_ns": 1_000_000_000 * ordinal}}],
                "result": {},
                "status": "succeeded",
            }
    root.mkdir(parents=True, exist_ok=True)
    (root / "run-manifest.json").write_bytes(
        canonical_json(
            {
                "analysis": {"pairwise": True},
                "created_at_utc": "2025-01-01T00:00:00Z",
                "dataset": {},
                "execution": {
                    "cycles": cycles,
                    "date_range": {"end": "2025-01-01", "start": "2025-01-01"},
                    "maximum_rows_per_shard": 10,
                    "parquet": {
                        "float_encoding": "byte_stream_split",
                        "float_type": "float32",
                    },
                    "result_format": "parquet",
                    "result_schema_id": COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
                    "shard_order": shards,
                    "target_order": list(TARGETS),
                },
                "id": "run-test",
                "heatstressbench": {
                    "git_commit": "a" * 40,
                    "source": "environment",
                    "source_state": "clean",
                    "version": "1.0.0.dev0",
                },
                "manifest_type": "run",
                "manifest_version": "9.0",
                "input": None,
                "metric": {"id": "wbgt", "operation_id": "liljegren-outdoor-wbgt-v1"},
                "purpose": "comparison",
                "reproduction": {
                    "dataset": "external-content-addressed",
                    "format_version": 1,
                    "runtime_images": "external-content-addressed",
                    "upstream_sources": "external-identified",
                },
                "scheduler": {
                    "maximum_materializers": 1,
                    "maximum_workers": 2,
                    "mode": "shard-affine",
                    "timings": "operational-only",
                },
                "targets": {},
            }
        )
    )
    _write_state(root, "run-test", units)
    return root


def _set_component_support(
    root: Path,
    targets: tuple[str, ...],
    components: tuple[str, ...],
    supported,
) -> None:
    for ordinal in (1, 2):
        for target in targets:
            path = root / "results" / "2025-01-01" / f"{ordinal:04d}" / target / "results.parquet"
            values = pq.read_table(path).to_pydict()
            for component in components:
                for index, row_id in enumerate(values["row_id"]):
                    if not supported(int(str(row_id).rsplit("-", 1)[1])):
                        values[f"{component}_status"][index] = "non-convergent"
                        values[f"{component}_c"][index] = None
            pq.write_table(
                pa.Table.from_pydict(values, schema=SCHEMA),
                path,
                compression="zstd",
                use_dictionary=["wbgt_status", "tg_status", "tnwb_status"],
                use_byte_stream_split=["wbgt_c", "tg_c", "tnwb_c"],
            )


def _pair(analysis, left: str, right: str, component: str = "wbgt"):
    rows = analysis.frames["pairwise_summary"]
    return rows[
        (rows.target_a == left) & (rows.target_b == right) & (rows.component == component)
    ].iloc[0]


def test_analysis_streams_all_pairs_statuses_and_deterministic_outliers(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("heatstressbench.app.analysis.pairwise._BATCH_SIZE", 3)
    root = _run(tmp_path)
    analysis = analyze_run(root)

    assert len(analysis.frames["pairwise_summary"]) == 165
    target = analysis.frames["target_summary"].set_index(["target", "component"])
    assert target.loc[("heatstress", "wbgt"), "total_rows"] == 12
    assert target.loc[("heatstress", "wbgt"), "mean_value_c"] == pytest.approx(5.5)
    assert target.loc[("argonne-liljegren-c", "wbgt"), "ok_rows"] == 11
    assert target.loc[("kwodzicki-pywbgt", "wbgt"), "non_ok_rows"] == 1
    assert target.loc[("heatstress", "wbgt"), "operational_execution_seconds"] == 3.0

    comparison = _pair(analysis, "argonne-liljegren-c", "heatstress")
    assert comparison["total_rows"] == 12
    assert comparison["mutually_ok_rows"] == 11
    assert comparison["mean_delta_a_minus_b_c"] == pytest.approx(1.0)
    assert comparison["mean_absolute_delta_c"] == pytest.approx(1.0)
    assert comparison["rmse_c"] == pytest.approx(1.0)
    assert comparison["within_1_0_c_count"] == 11

    overlap = analysis.frames["pairwise_status_counts"]
    overlap = overlap[
        (overlap.target_a == "argonne-liljegren-c")
        & (overlap.target_b == "kwodzicki-pywbgt")
        & (overlap.component == "wbgt")
    ].set_index(["target_a_status", "target_b_status"])
    assert overlap.loc[("ok", "ok"), "count"] == 10
    assert overlap.loc[("non-convergent", "ok"), "count"] == 1
    assert overlap.loc[("ok", "non-convergent"), "count"] == 1

    outliers = analysis.frames["pairwise_outliers"]
    outliers = outliers[
        (outliers.target_a == "argonne-liljegren-c")
        & (outliers.target_b == "heatstress")
        & (outliers.component == "wbgt")
    ]
    assert outliers["rank"].tolist() == list(range(1, 11))
    assert outliers["row_id"].tolist() == [
        "row-000",
        "row-002",
        "row-003",
        "row-004",
        "row-005",
        "row-006",
        "row-007",
        "row-008",
        "row-009",
        "row-010",
    ]


def test_analysis_combines_multiple_cycles_and_shards(tmp_path: Path) -> None:
    analysis = analyze_run(_run(tmp_path, cycles=2))
    target = analysis.frames["target_summary"].set_index(["target", "component"])
    assert target.loc[("heatstress", "wbgt"), "total_rows"] == 24
    assert target.loc[("argonne-liljegren-c", "wbgt"), "ok_rows"] == 22
    comparison = _pair(analysis, "argonne-liljegren-c", "kwodzicki-pywbgt")
    assert comparison["total_rows"] == 24
    assert comparison["mutually_ok_rows"] == 20


def test_analysis_retains_supported_pairs_when_one_component_has_no_support(
    tmp_path: Path,
) -> None:
    root = _run(tmp_path)
    _set_component_support(root, ("thermofeel",), ("tnwb",), lambda _row: False)

    analysis = analyze_run(root)

    supported = _pair(analysis, "heatstress", "heatstress-r", "tnwb")
    assert supported["mutually_ok_rows"] == 12
    unsupported = _pair(analysis, "heatstress", "thermofeel", "tnwb")
    assert unsupported["mutually_ok_rows"] == 0
    assert unsupported["within_1_0_c_count"] == 0
    assert pd.isna(unsupported["mean_delta_a_minus_b_c"])
    assert pd.isna(unsupported["within_1_0_c_percentage"])


def test_analysis_reports_zero_overlap_for_disjoint_successes(tmp_path: Path) -> None:
    root = _run(tmp_path)
    _set_component_support(root, ("heatstress",), ("tnwb",), lambda row: row % 2 == 0)
    _set_component_support(root, ("heatstress-r",), ("tnwb",), lambda row: row % 2 == 1)

    analysis = analyze_run(root)
    comparison = _pair(analysis, "heatstress", "heatstress-r", "tnwb")

    assert comparison["mutually_ok_rows"] == 0
    assert comparison["matched_success_percentage"] == 0
    assert pd.isna(comparison["maximum_absolute_delta_c"])


def test_all_unsuccessful_run_writes_diagnostic_report_and_header_only_outliers(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "heatstressbench.app.provenance.resolve_source_identity",
        lambda: {
            "git_commit": "a" * 40,
            "source": "environment",
            "source_state": "clean",
            "version": "1.0.0.dev0",
        },
    )
    root = _run(tmp_path)
    _set_component_support(root, tuple(TARGETS), ("wbgt", "tg", "tnwb"), lambda _row: False)

    assert main(["analyze", str(root), "--json"]) == 0
    capsys.readouterr()
    output = default_analysis_output(root)
    target = pd.read_csv(output / "target-summary.csv")
    pairs = pd.read_csv(output / "pairwise-summary.csv")
    outliers = pd.read_csv(output / "pairwise-outliers.csv")

    assert target["ok_rows"].eq(0).all()
    assert target["mean_value_c"].isna().all()
    assert pairs["mutually_ok_rows"].eq(0).all()
    assert pairs["within_1_0_c_count"].eq(0).all()
    assert pairs["rmse_c"].isna().all()
    assert outliers.empty
    assert "No supported pairwise comparisons" in (output / "report.md").read_text()


def test_analysis_writes_stable_csv_markdown_and_cli_output(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(
        "heatstressbench.app.provenance.resolve_source_identity",
        lambda: {
            "git_commit": "a" * 40,
            "source": "environment",
            "source_state": "clean",
            "version": "1.0.0.dev0",
        },
    )
    root = _run(tmp_path)
    analysis = analyze_run(root)
    output = default_analysis_output(root)
    assert output == root / "analysis" / "pairwise"

    result = write_pairwise_analysis(analysis, output)
    assert result["pairs"] == 165
    assert sorted(path.name for path in output.iterdir()) == [
        "pairwise-outliers.csv",
        "pairwise-status-counts.csv",
        "pairwise-summary.csv",
        "report.md",
        "run-summary.csv",
        "target-status-counts.csv",
        "target-summary.csv",
    ]
    assert "Signed differences are Target A minus Target B" in (output / "report.md").read_text()
    assert b"\r" not in (output / "pairwise-summary.csv").read_bytes()
    with pytest.raises(RunError, match="already exists"):
        write_pairwise_analysis(analysis, output)
    write_pairwise_analysis(analysis, output, overwrite=True)

    assert main(["analyze", str(root), "--overwrite", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["analysis"]["output"] == str(output.resolve())
    assert (root / "analysis" / "manifest.json").is_file()


@pytest.mark.parametrize("defect", ["identity", "status-value", "running", "manifest"])
def test_analysis_rejects_invalid_run_results(tmp_path: Path, defect: str) -> None:
    root = _run(tmp_path)
    if defect in {"identity", "status-value"}:
        result = root / "results" / "2025-01-01" / "0001" / "heatstress"
        _write_result(
            result,
            "heatstress",
            list(range(6)),
            changed_row_id=defect == "identity",
            bad_status_value=defect == "status-value",
        )
    else:
        if defect == "running":

            def mark_running(value: dict[str, object]) -> None:
                verification = value["verification"]
                assert isinstance(verification, dict)
                verification["status"] = "running"

            run_state.update_run_state(root, mark_running)
        else:
            path = root / "run-manifest.json"
            run = json.loads(path.read_text())
            run["manifest_type"] = "unknown"
            path.write_bytes(canonical_json(run))
    with pytest.raises(RunError):
        analyze_run(root)


def test_analysis_rejects_unclosed_prior_attempt(tmp_path: Path) -> None:
    root = _run(tmp_path)
    key = "2025-01-01-0001::heatstress"
    state = run_state.unit(root, key)
    assert state is not None
    state["attempts"].insert(
        0,
        {
            "completed_at_utc": None,
            "failure": None,
            "measurement": None,
            "ordinal": 1,
            "started_at_utc": "2025-01-01T00:00:00Z",
        },
    )
    run_state.write_unit(root, key, state)

    with pytest.raises(RunError, match="state is malformed"):
        analyze_run(root)


def test_analysis_rejects_run_and_parent_as_outputs(tmp_path: Path) -> None:
    root = _run(tmp_path)
    analysis = analyze_run(root)
    with pytest.raises(RunError, match="RUN/analysis"):
        write_pairwise_analysis(analysis, root)
    with pytest.raises(RunError, match="RUN/analysis"):
        write_pairwise_analysis(analysis, root.parent)


def test_analysis_rejects_symlinked_results(tmp_path: Path, symlink_or_skip) -> None:
    root = _run(tmp_path)
    result = root / "results" / "2025-01-01" / "0001" / "heatstress" / "results.parquet"
    outside = tmp_path / "outside.parquet"
    result.replace(outside)
    symlink_or_skip(result, outside)
    with pytest.raises(RunError, match="unsafe"):
        analyze_run(root)


def test_analysis_output_failure_leaves_no_partial_directory(tmp_path: Path, monkeypatch) -> None:
    analysis = analyze_run(_run(tmp_path))
    output = analysis.run / "analysis" / "failure"

    def fail(*args, **kwargs):
        raise OSError("simulated write failure")

    monkeypatch.setattr(pd.DataFrame, "to_csv", fail)
    with pytest.raises(OSError, match="simulated"):
        write_pairwise_analysis(analysis, output)
    assert not output.exists()
    assert not list(output.parent.glob(".failure.tmp-*"))


def test_decomposition_analysis_emits_anchor_conditional_contrasts(tmp_path: Path) -> None:
    root = tmp_path / ".hsb" / "runs" / "decomposition"
    units = {}
    for target in TARGETS:
        directory = root / "results" / "all" / "0001" / target
        directory.mkdir(parents=True, exist_ok=True)
        content = (
            ",".join(DECOMPOSITION_EVIDENCE_HEADER)
            + "\n"
            + "".join(
                f"1,row-{index:03d},{index + 1},ok,{index + OFFSETS[target]},"
                f"ok,{index + OFFSETS[target]},ok,{index + OFFSETS[target]},"
                "50,10,0.5,500,0.8,2,1010,0.8,20\n"
                for index in range(4)
            )
        )
        (directory / "evidence.csv").write_text(content, encoding="ascii", newline="\n")
        (directory / "result-manifest.json").write_bytes(
            canonical_json(
                {
                    "result_rows": 4,
                    "format_version": 3,
                    "results_schema_id": DECOMPOSITION_EVIDENCE_SCHEMA_ID,
                    "results_sha256": hashlib.sha256(content.encode("ascii")).hexdigest(),
                    "target_id": target,
                }
            )
        )
        units[f"decomposition-sweep-all::{target}"] = {
            "attempts": [{"measurement": {"duration_ns": 1_000_000_000}}],
            "result": {},
            "status": "succeeded",
        }
    dataset = root / "dataset"
    dataset.mkdir()
    (dataset / "design.json").write_bytes(
        canonical_json(
            {
                "factors": {"air_temperature_c": [], "wind_speed_m_s": []},
                "target_policies": {
                    target: {
                        "pressure_hpa": {"policy": "swept"},
                        "direct_fraction": {"policy": "swept"},
                    }
                    for target in TARGETS
                },
            }
        )
    )
    (dataset / "design-cases.csv").write_text(
        "case_id,row_id,anchor_id,kind,factor_a,level_a,tier_a,factor_b,level_b,"
        "tier_b,baseline_row_id,factor_a_row_id,factor_b_row_id\n"
        "case-1,row-000,anchor,baseline,,,,,,,row-000,,\n"
        "case-2,row-001,anchor,main,air_temperature_c,30,reference,,,,row-000,row-001,\n"
        "case-3,row-002,anchor,main,wind_speed_m_s,2,reference,,,,row-000,row-002,\n"
        "case-4,row-003,anchor,interaction,air_temperature_c,30,reference,"
        "wind_speed_m_s,2,reference,row-000,row-001,row-002\n",
        encoding="ascii",
    )
    (root / "run-manifest.json").write_bytes(
        canonical_json(
            {
                "analysis": {"pairwise": True},
                "created_at_utc": "2025-01-01T00:00:00Z",
                "dataset": {"accepted_rows": 4, "preset": "decomposition-sweep"},
                "execution": {
                    "cycles": 1,
                    "maximum_rows_per_shard": 4,
                    "result_format": "csv",
                    "shard_order": [
                        {
                            "candidate_rows": 4,
                            "id": "decomposition-sweep-all",
                            "ordinal": 1,
                            "partition": "all",
                        }
                    ],
                    "target_order": list(TARGETS),
                },
                "heatstressbench": {
                    "git_commit": "a" * 40,
                    "source": "environment",
                    "source_state": "clean",
                    "version": "1.0.0.dev0",
                },
                "id": "run-decomposition-test",
                "input": None,
                "manifest_type": "run",
                "manifest_version": "9.0",
                "metric": {"id": "wbgt", "operation_id": "liljegren-outdoor-wbgt-v1"},
                "purpose": "decomposition",
                "reproduction": {
                    "dataset": "bundled",
                    "format_version": 1,
                    "runtime_images": "external-content-addressed",
                    "upstream_sources": "external-identified",
                },
                "scheduler": {
                    "maximum_materializers": 1,
                    "maximum_workers": 1,
                    "mode": "shard-affine",
                    "timings": "operational-only",
                },
                "targets": {},
            }
        )
    )
    _write_state(root, "run-decomposition-test", units)

    analysis = analyze_run(root)
    run_record, run_targets, cycles = load_decomposition_run(root)
    assert run_record["id"] == "run-decomposition-test"
    assert run_targets == list(TARGETS)
    assert cycles == 1
    scenario = analysis.frames["scenario_pairwise_summary"]
    assert set(scenario["scenario"]) == {"anchor"}
    assert set(scenario["rows_per_cycle"]) == {4}
    main = analysis.frames["factor_main_effects"]
    row = main[
        (main.target_a == "heatstress")
        & (main.target_b == "heatstress-r")
        & (main.factor_a == "air_temperature_c")
    ].iloc[0]
    assert row["effect_on_delta_c"] == pytest.approx(0)
    interaction = analysis.frames["factor_interactions"]
    row = interaction[
        (interaction.target_a == "heatstress") & (interaction.target_b == "heatstress-r")
    ].iloc[0]
    assert row["interaction_c"] == pytest.approx(0)
    assert not analysis.frames["factor_envelopes"].empty
    assert "not global factor importance" in analysis.markdown

    output = root / "analysis" / "decomposition"
    write_pairwise_analysis(analysis, output)
    assert (output / "factor-main-effects.csv").is_file()
    assert (output / "factor-interactions.csv").is_file()
    assert (output / "factor-status-effects.csv").is_file()
    assert (output / "factor-envelopes.csv").is_file()
    assert (output / "effective-inputs.csv").is_file()
    assert (output / "scenario-pairwise-summary.csv").is_file()
    assert "Pairwise comparison by decomposition scenario" in (output / "report.md").read_text()


def test_decomposition_loader_rejects_obsolete_run_record(tmp_path: Path) -> None:
    root = tmp_path / "obsolete"
    root.mkdir()
    (root / "run.json").write_text("{}", encoding="ascii")
    with pytest.raises(RunError, match="run record is unavailable"):
        load_decomposition_run(root)

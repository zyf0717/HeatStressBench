from __future__ import annotations

import csv
import hashlib
from pathlib import Path

import pytest

from heatstressbench.app import campaigns
from heatstressbench.app.data.adapters import wbgt_bundle
from heatstressbench.app.data.bundle import DatasetBundle
from heatstressbench.app.data.generator_n import generate_bundle
from heatstressbench.app.data.local_csv import SCHEMA_ID as LOCAL_CSV_SCHEMA_ID
from heatstressbench.app.wbgt.realistic import TARGETS, project_canonical_workload
from heatstressbench.errors import BundleError, CampaignError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, sha256_file


def _images() -> dict[str, dict[str, str]]:
    return {
        target: {
            "reference": f"hsb/{target}:test",
            "resolved_id": f"sha256:{index:064x}",
        }
        for index, target in enumerate(TARGETS, start=1)
    }


def _mount(command: list[str], destination: str) -> Path:
    value = next(item for item in command if f",dst={destination}" in item)
    return Path(value.split(",src=", 1)[1].split(",dst=", 1)[0])


def _fake_process(fail: set[str] | None = None, calls: list[str] | None = None):
    failures = fail if fail is not None else set()

    def execute(command: list[str], timeout: int, name: str) -> Measurement:
        del timeout
        target = next(
            target
            for target in sorted(TARGETS, key=len, reverse=True)
            if name.startswith(f"hsb-campaign-{target}-")
        )
        if calls is not None:
            calls.append(target)
        if target in failures:
            return Measurement(1, 1, False, 0)
        output = _mount(command, "/output")
        workload = _mount(command, "/input/workload.csv")
        configuration = _mount(command, "/input/run-config.json")
        output.mkdir(parents=True, exist_ok=True)
        cycles = int(command[-2])
        row_count = sum(1 for _ in workload.open(encoding="ascii")) - 1
        lines = ["cycle_ordinal,row_id,row_ordinal,status,value_c\n"]
        for cycle in range(1, cycles + 1):
            for ordinal in range(1, row_count + 1):
                lines.append(f"{cycle},wbgt-row-{ordinal:08d},{ordinal},ok,30\n")
        results = "".join(lines).encode("ascii")
        (output / "results.csv").write_bytes(results)
        image_id = next(
            item.removeprefix("HSB_IMAGE_ID=")
            for item in command
            if item.startswith("HSB_IMAGE_ID=")
        )
        manifest = {
            "cycles": cycles,
            "image_id": image_id,
            "result_rows": row_count * cycles,
            "results_sha256": hashlib.sha256(results).hexdigest(),
            "run_configuration_sha256": sha256_file(configuration),
            "target_id": target,
        }
        (output / "result-manifest.json").write_bytes(canonical_json(manifest))
        return Measurement(1, 0, False, 0)

    return execute


def _canonical_row(row_id: str = "source-1") -> dict[str, str]:
    return {
        "row_id": row_id,
        "air_temperature_c": "30",
        "dew_point_c": "24",
        "wind_speed_m_s": "2",
        "solar_radiation_w_m2": "600",
        "timestamp_utc": "2025-03-01T00:00:00Z",
        "longitude_deg_east": "103.8",
        "latitude_deg_north": "1.3",
        "pressure_hpa": "999",
        "direct_fraction": "0.2",
    }


def _write_rows(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="ascii", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _synthetic_bundle(root: Path, profile: str) -> tuple[str, str, DatasetBundle]:
    canonical = _canonical_row()
    if profile in {"generator-n", "local-csv"}:
        variant = "generated"
        row = canonical
        schema = "hsb-wbgt-input-v1" if profile == "generator-n" else "hsb-wbgt-dataset-v1"
    elif profile == "nasa-power":
        variant = "nasa-power"
        schema = "hsb-wbgt-realistic-input-v1"
        row = {
            **canonical,
            "wind_speed_10m_m_s": canonical["wind_speed_m_s"],
            "ghi_w_m2": canonical["solar_radiation_w_m2"],
            "interval_start_utc": canonical["timestamp_utc"],
            "solar_geometry_time_utc": canonical["timestamp_utc"],
            "normalized_dhi_w_m2": "120",
            "location_id": "singapore",
            "window_id": "march",
        }
    else:
        variant = "era5"
        schema = "hsb-era5-land-hourly-v1"
        row = {
            **canonical,
            "wind_speed_10m_m_s": canonical["wind_speed_m_s"],
            "ghi_w_m2": canonical["solar_radiation_w_m2"],
            "interval_start_utc": canonical["timestamp_utc"],
            "interval_end_utc": "2025-03-01T01:00:00Z",
            "solar_geometry_time_utc": canonical["timestamp_utc"],
            "normalized_dhi_w_m2": "120",
            "region_id": "singapore",
            "grid_cell_id": "cell-1",
        }
    source = root / "data.csv"
    _write_rows(source, [row])
    (root / "manifest.json").write_bytes(canonical_json({"schema": schema}))
    bundle = DatasetBundle(root, "sha256:" + "a" * 64, schema, "generated", 1, 0, {"data": source})
    return profile, variant, bundle


def _generic_bundle(root: Path, artifacts: object) -> None:
    root.mkdir()
    data = ",".join(_canonical_row().values()).encode("ascii") + b"\n"
    (root / "data.csv").write_bytes(data)
    manifest = {
        "artifacts": artifacts,
        "bundle_id": "sha256:" + "a" * 64,
        "classification": "generated",
        "counts": {"accepted_rows": 1, "rejected_rows": 0},
        "format_version": 1,
        "immutable_inputs": {},
        "schema_id": LOCAL_CSV_SCHEMA_ID,
        "source": {},
        "transformation": {},
    }
    (root / "manifest.json").write_bytes(canonical_json(manifest))


def test_image_mappings_are_exact_and_resolved_in_target_order() -> None:
    values = [f"{target}=tag-{target}" for target in reversed(TARGETS)]
    seen: list[str] = []

    def resolver(reference: str) -> str:
        seen.append(reference)
        return "sha256:" + "a" * 64

    result = campaigns.resolve_images(values, resolver)
    assert list(result) == list(TARGETS)
    assert seen == [f"tag-{target}" for target in TARGETS]
    with pytest.raises(CampaignError, match="all six"):
        campaigns.resolve_images(values[:-1], resolver)
    with pytest.raises(CampaignError, match="distinct"):
        campaigns.resolve_images([*values, values[0]], resolver)


@pytest.mark.parametrize("case", ["absolute", "duplicate", "traversal", "missing", "malformed"])
def test_bundle_resolver_rejects_unsafe_executable_declarations(tmp_path: Path, case: str) -> None:
    digest = hashlib.sha256(",".join(_canonical_row().values()).encode("ascii") + b"\n").hexdigest()
    artifact: object = {"path": "data.csv", "role": "data", "sha256": digest}
    artifacts: object = [artifact]
    if case == "absolute":
        artifacts = [
            {"path": str((tmp_path / "outside.csv").resolve()), "role": "data", "sha256": digest}
        ]
    elif case == "duplicate":
        artifacts = [artifact, {"path": "other.csv", "role": "data", "sha256": digest}]
    elif case == "traversal":
        artifacts = [{"path": "../outside.csv", "role": "data", "sha256": digest}]
    elif case == "missing":
        artifacts = [{"path": "missing.csv", "role": "data", "sha256": digest}]
    elif case == "malformed":
        artifacts = {"data": artifact}
    root = tmp_path / case
    _generic_bundle(root, artifacts)
    if case == "duplicate":
        (root / "other.csv").write_bytes((root / "data.csv").read_bytes())
    with pytest.raises(BundleError):
        wbgt_bundle(root)


def test_bundle_resolver_rejects_symlinked_executable(tmp_path: Path) -> None:
    content = ",".join(_canonical_row().values()).encode("ascii") + b"\n"
    root = tmp_path / "bundle"
    digest = hashlib.sha256(content).hexdigest()
    _generic_bundle(root, [{"path": "data.csv", "role": "data", "sha256": digest}])
    (root / "data.csv").unlink()
    (root / "real.csv").write_bytes(content)
    (root / "data.csv").symlink_to(root / "real.csv")
    with pytest.raises(BundleError, match="unsafe"):
        wbgt_bundle(root)


def test_bundle_resolver_rejects_unsupported_schema(tmp_path: Path) -> None:
    root = tmp_path / "unsupported"
    root.mkdir()
    (root / "manifest.json").write_bytes(canonical_json({"schema_id": "unknown-v1"}))
    with pytest.raises(BundleError, match="unsupported"):
        wbgt_bundle(root)


@pytest.mark.parametrize("profile", ["generator-n", "local-csv", "nasa-power", "era5"])
def test_all_bundle_profiles_generate_six_target_projections(
    tmp_path: Path, monkeypatch, profile: str
) -> None:
    dataset = tmp_path / f"dataset-{profile}"
    dataset.mkdir()
    bundle = _synthetic_bundle(dataset, profile)
    monkeypatch.setattr(campaigns, "wbgt_bundle", lambda path: bundle)
    output = tmp_path / f"campaign-{profile}"
    campaign = campaigns._prepare_campaign(dataset, output, _images(), 1, 5)
    assert campaign["dataset"]["profile"] == profile  # type: ignore[index]
    assert set((output / "workloads").glob("*.csv")) == {
        output / "workloads" / f"{target}.csv" for target in TARGETS
    }
    assert len(list((output / "maps").glob("*.csv"))) == 6


def test_campaign_success_resume_verify_and_closed_inventory(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(campaigns, "run_process", _fake_process())
    output = tmp_path / "campaign"
    result = campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    assert result["status"] == "succeeded"
    assert campaigns.resume(output)["status"] == "succeeded"
    assert campaigns.verify(output)["status"] == "succeeded"
    assert len(result["artifacts"]) == 30

    extra = output / "unowned.txt"
    extra.write_text("unexpected", encoding="ascii")
    with pytest.raises(CampaignError, match="inventory"):
        campaigns.verify(output)
    extra.unlink()

    link = output / "linked-results.csv"
    link.symlink_to(output / "results" / TARGETS[0] / "results.csv")
    with pytest.raises(CampaignError, match="symlink"):
        campaigns.verify(output)
    link.unlink()

    results = output / "results" / TARGETS[0] / "results.csv"
    original = results.read_bytes()
    results.chmod(0o644)
    results.write_bytes(original + b"tamper")
    with pytest.raises(CampaignError, match="inventory"):
        campaigns.verify(output)
    results.write_bytes(original)
    results.chmod(0o444)
    assert campaigns.verify(output)["status"] == "succeeded"


def test_campaign_attempts_all_targets_then_resumes_only_failure(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(campaigns, "run_process", _fake_process(failures, calls))
    output = tmp_path / "campaign"
    with pytest.raises(CampaignError, match="heatstress-jl"):
        campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    assert calls == list(TARGETS)
    partial = campaigns.verify(output)
    assert partial["status"] == "failed"
    assert partial["targets"]["heatstress-jl"]["status"] == "failed"  # type: ignore[index]

    failures.clear()
    calls.clear()
    resumed = campaigns.resume(output)
    assert calls == ["heatstress-jl"]
    assert resumed["status"] == "succeeded"
    assert len(resumed["targets"]["heatstress-jl"]["attempts"]) == 2  # type: ignore[index]


def test_canonical_projection_is_deterministic_and_normalizes_fixed_controls(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.csv"
    _write_rows(source, [_canonical_row("original")])
    left = project_canonical_workload(
        source, tmp_path / "left.csv", tmp_path / "left-map.csv", TARGETS[0]
    )
    right = project_canonical_workload(
        source, tmp_path / "right.csv", tmp_path / "right-map.csv", TARGETS[1]
    )
    assert left.input_sha256 == right.input_sha256
    row = next(csv.DictReader((tmp_path / "left.csv").open(encoding="ascii")))
    assert row["row_id"] == "wbgt-row-00000001"
    assert row["pressure_hpa"] == "1010" and row["direct_fraction"] == "0.8"
    assert (tmp_path / "left-map.csv").read_text() == (
        "projected_row_id,source_row_id\nwbgt-row-00000001,original\n"
    )


def test_campaign_result_identity_preserves_non_success_status(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    _write_rows(workload, [_canonical_row("row-1")])
    output = tmp_path / "output"
    output.mkdir()
    results = b"cycle_ordinal,row_id,row_ordinal,status,value_c\n1,row-1,1,non-convergent,\n"
    (output / "results.csv").write_bytes(results)
    configuration_digest = "b" * 64
    manifest = {
        "cycles": 1,
        "result_rows": 1,
        "results_sha256": hashlib.sha256(results).hexdigest(),
        "run_configuration_sha256": configuration_digest,
        "target_id": "pywbgt",
    }
    (output / "result-manifest.json").write_bytes(canonical_json(manifest))
    identity = campaigns._result_identity(
        output,
        workload,
        "pywbgt",
        {
            "configuration": {"sha256": configuration_digest},
            "image": {"resolved_id": "sha256:" + "a" * 64},
        },
        1,
    )
    assert identity["statuses"] == {"non-convergent": 1}

from __future__ import annotations

import csv
import hashlib
import subprocess
from pathlib import Path

import pytest

from heatstressbench.app import campaigns, provenance
from heatstressbench.app.audit import audit_campaign
from heatstressbench.app.campaigns.timeout import timeout_for_rows
from heatstressbench.app.data.adapters import wbgt_bundle
from heatstressbench.app.data.bundle import DatasetBundle
from heatstressbench.app.data.decomposition import generate_decomposition_bundle
from heatstressbench.app.data.generator_n import generate_bundle
from heatstressbench.app.data.local_csv import SCHEMA_ID as LOCAL_CSV_SCHEMA_ID
from heatstressbench.app.data.sharded import adapter_for_manifest
from heatstressbench.app.results import result_store
from heatstressbench.app.wbgt.realistic import TARGETS, project_canonical_workload
from heatstressbench.errors import BundleError, CampaignError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, read_object, sha256_file

SOURCE_IDENTITY = {
    "version": "1.0.0.dev0",
    "git_commit": "a" * 40,
    "source_state": "clean",
    "source": "environment",
}
PLATFORM = {"os": "linux", "architecture": "amd64", "variant": None}


@pytest.fixture(autouse=True)
def _stable_provenance(monkeypatch) -> None:
    monkeypatch.setattr(campaigns, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))

    def inspect(reference: str) -> dict[str, object]:
        return {"reference": reference, "resolved_id": reference, "platform": dict(PLATFORM)}

    monkeypatch.setattr(campaigns, "inspect_image", inspect)


def _images() -> dict[str, dict[str, str]]:
    return {
        target: {
            "reference": f"hsb/{target}:test",
            "resolved_id": f"sha256:{index:064x}",
            "platform": dict(PLATFORM),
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


def test_source_identity_from_clean_environment(monkeypatch) -> None:
    monkeypatch.setenv("HEATSTRESSBENCH_GIT_COMMIT", "b" * 40)
    monkeypatch.setenv("HEATSTRESSBENCH_SOURCE_STATE", "clean")
    monkeypatch.setattr(provenance.metadata, "version", lambda name: "1.2.3")
    assert provenance.resolve_source_identity() == {
        "version": "1.2.3",
        "git_commit": "b" * 40,
        "source_state": "clean",
        "source": "environment",
    }


@pytest.mark.parametrize(
    ("commit", "state"),
    [("B" * 40, "clean"), ("b" * 39, "clean"), ("b" * 40, None)],
)
def test_source_identity_rejects_malformed_environment(
    monkeypatch, commit: str, state: str | None
) -> None:
    monkeypatch.setenv("HEATSTRESSBENCH_GIT_COMMIT", commit)
    if state is None:
        monkeypatch.delenv("HEATSTRESSBENCH_SOURCE_STATE", raising=False)
    else:
        monkeypatch.setenv("HEATSTRESSBENCH_SOURCE_STATE", state)
    with pytest.raises(CampaignError, match="source revision is unavailable"):
        provenance.resolve_source_identity()


@pytest.mark.parametrize(("status", "state"), [("", "clean"), ("?? new.py\n", "dirty")])
def test_source_identity_from_git(monkeypatch, status: str, state: str) -> None:
    monkeypatch.delenv("HEATSTRESSBENCH_GIT_COMMIT", raising=False)
    results = iter(
        [
            subprocess.CompletedProcess([], 0, "c" * 40 + "\n", ""),
            subprocess.CompletedProcess([], 0, status, ""),
        ]
    )
    monkeypatch.setattr(provenance.subprocess, "run", lambda *args, **kwargs: next(results))
    identity = provenance.resolve_source_identity()
    assert identity["git_commit"] == "c" * 40
    assert identity["source_state"] == state
    assert identity["source"] == "git"


def test_source_identity_rejects_unavailable_git(monkeypatch) -> None:
    monkeypatch.delenv("HEATSTRESSBENCH_GIT_COMMIT", raising=False)

    def unavailable(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError

    monkeypatch.setattr(provenance.subprocess, "run", unavailable)
    with pytest.raises(CampaignError, match="source revision is unavailable"):
        provenance.resolve_source_identity()


def test_campaign_creation_records_unavailable_source_without_gating(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(
        campaigns,
        "resolve_source_identity",
        lambda: (_ for _ in ()).throw(CampaignError("source unavailable")),
    )
    monkeypatch.setattr(campaigns, "run_process", _fake_process())

    result = campaigns.start(dataset, tmp_path / "campaign", _images(), cycles=1, timeout=5)

    assert result["heatstressbench"]["source"] == "unavailable"  # type: ignore[index]
    assert result["heatstressbench"]["source_state"] == "unknown"  # type: ignore[index]


def test_image_mappings_are_exact_and_resolved_in_target_order() -> None:
    values = [f"{target}=tag-{target}" for target in reversed(TARGETS)]
    seen: list[str] = []

    def resolver(reference: str) -> dict[str, object]:
        seen.append(reference)
        return {
            "reference": reference,
            "resolved_id": "sha256:" + "a" * 64,
            "platform": dict(PLATFORM),
        }

    result = campaigns.resolve_images(values, resolver)
    assert list(result) == list(TARGETS)
    assert seen == [f"tag-{target}" for target in TARGETS]
    with pytest.raises(CampaignError, match="every selected"):
        campaigns.resolve_images(values[:-1], resolver)
    with pytest.raises(CampaignError, match="distinct"):
        campaigns.resolve_images([*values, values[0]], resolver)


def test_campaign_targets_are_canonical_and_images_match_selection() -> None:
    selected = TARGETS[1:]
    values = [f"{target}=tag-{target}" for target in reversed(selected)]

    def resolver(reference: str) -> dict[str, object]:
        return {
            "reference": reference,
            "resolved_id": "sha256:" + "a" * 64,
            "platform": dict(PLATFORM),
        }

    assert campaigns.resolve_targets(list(reversed(selected))) == tuple(reversed(selected))
    assert tuple(campaigns.resolve_images(values, resolver, targets=selected)) == selected
    with pytest.raises(CampaignError, match="every selected"):
        campaigns.resolve_images(values[:-1], resolver, targets=selected)
    with pytest.raises(CampaignError, match="distinct packaged"):
        campaigns.resolve_targets([selected[0], selected[0]])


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


def test_bundle_resolver_rejects_symlinked_executable(tmp_path: Path, symlink_or_skip) -> None:
    content = ",".join(_canonical_row().values()).encode("ascii") + b"\n"
    root = tmp_path / "bundle"
    digest = hashlib.sha256(content).hexdigest()
    _generic_bundle(root, [{"path": "data.csv", "role": "data", "sha256": digest}])
    (root / "data.csv").unlink()
    (root / "real.csv").write_bytes(content)
    symlink_or_skip(root / "data.csv", root / "real.csv")
    with pytest.raises(BundleError, match="unsafe"):
        wbgt_bundle(root)


def test_bundle_resolver_rejects_unsupported_schema(tmp_path: Path) -> None:
    root = tmp_path / "unsupported"
    root.mkdir()
    (root / "manifest.json").write_bytes(canonical_json({"schema_id": "unknown-v1"}))
    with pytest.raises(BundleError, match="unsupported"):
        wbgt_bundle(root)


def test_non_era5_bundle_selects_single_shard_csv_results(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)

    adapter = adapter_for_manifest(dataset / "manifest.json")

    assert adapter is not None
    assert adapter.result_format == "csv"
    assert len(adapter.execution_shards(adapter.verify_dataset(dataset), 1)) == 1


def test_multiple_shards_require_parquet_results() -> None:
    assert result_store("csv", shard_count=1).id == "csv"
    assert result_store("parquet", shard_count=2).id == "parquet"
    with pytest.raises(CampaignError, match="multi-shard campaigns require"):
        result_store("csv", shard_count=2)


@pytest.mark.parametrize(
    ("row_count", "expected"),
    [(1, 240), (100_000, 240), (100_001, 480), (200_000, 480), (200_001, 720)],
)
def test_campaign_target_timeout_scales_by_row_count(row_count: int, expected: int) -> None:
    assert timeout_for_rows(row_count) == expected


def test_campaign_default_timeout_uses_projected_row_count(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(campaigns, "run_process", _fake_process())

    campaign = campaigns.start(dataset, tmp_path / "campaign", _images(), cycles=1, timeout=None)

    assert campaign["execution"]["timeout_seconds"] == 240  # type: ignore[index]


def test_campaign_success_resume_verify_and_closed_inventory(
    tmp_path: Path, monkeypatch, symlink_or_skip
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(campaigns, "run_process", _fake_process())
    output = tmp_path / "campaign"
    result = campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    assert result["status"] == "succeeded"
    assert campaigns.resume(output)["status"] == "succeeded"
    assert campaigns.verify(output)["status"] == "succeeded"
    assert result["handler"] == "campaign"
    assert result["execution"]["result_format"] == "csv"  # type: ignore[index]
    assert result["heatstressbench"] == SOURCE_IDENTITY
    assert all(record["upstream"] for record in result["targets"].values())  # type: ignore[union-attr]
    assert all(record["image"]["platform"] == PLATFORM for record in result["targets"].values())  # type: ignore[union-attr,index]
    assert not any(
        Path(value).is_absolute()
        for value in result["heatstressbench"].values()  # type: ignore[union-attr]
        if isinstance(value, str)
    )

    manifest = read_object(output / "campaign.json")
    manifest["research_note"] = {"reviewed": False}
    (output / "campaign.json").write_bytes(canonical_json(manifest))
    state_path = output / "state" / "all" / "0001" / f"{TARGETS[0]}.json"
    state = read_object(state_path)
    state["research_note"] = "extension fields are advisory"
    state_path.write_bytes(canonical_json(state))
    assert campaigns.verify(output)["status"] == "succeeded"

    extra = output / "unowned.txt"
    extra.write_text("unexpected", encoding="ascii")
    assert campaigns.verify(output)["status"] == "succeeded"
    extra.unlink()

    link = output / "linked-results.csv"
    symlink_or_skip(link, output / "results" / "all" / "0001" / TARGETS[0] / "results.csv")
    assert campaigns.verify(output)["status"] == "succeeded"
    link.unlink()

    results = output / "results" / "all" / "0001" / TARGETS[0] / "results.csv"
    original = results.read_bytes()
    results.chmod(0o644)
    results.write_bytes(original + b"tamper")
    with pytest.raises(CampaignError, match="result"):
        campaigns.verify(output)
    results.write_bytes(original)
    results.chmod(0o444)
    assert campaigns.verify(output)["status"] == "succeeded"


def test_decomposition_campaign_runs_once_per_target_serially(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "decomposition"
    generate_decomposition_bundle(dataset)
    calls: list[str] = []
    monkeypatch.setattr(campaigns, "run_process", _fake_process(calls=calls))

    result = campaigns.start(
        dataset,
        tmp_path / "campaign",
        _images(),
        cycles=1,
        timeout=5,
    )

    assert result["manifest_version"] == 1
    assert calls == list(TARGETS)
    assert result["execution"]["result_format"] == "csv"  # type: ignore[index]
    assert result["dataset"]["profile"] == "decomposition-sweep"  # type: ignore[index]
    assert {
        artifact["path"]
        for artifact in result["dataset"]["analysis_artifacts"]  # type: ignore[index,union-attr]
    } == {"dataset/design-cases.csv", "dataset/design.json"}


def test_campaign_attempts_all_targets_then_resumes_only_failure(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(campaigns, "run_process", _fake_process(failures, calls))
    output = tmp_path / "campaign"
    with pytest.raises(CampaignError, match="failed execution units"):
        campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    assert calls == list(TARGETS)
    partial = campaigns.verify(output)
    assert partial["status"] == "failed"
    failed_state = read_object(output / "state/all/0001/heatstress-jl.json")
    assert failed_state["status"] == "failed"

    failures.clear()
    calls.clear()
    resumed = campaigns.resume(output)
    assert calls == ["heatstress-jl"]
    assert resumed["status"] == "succeeded"
    retried_state = read_object(output / "state/all/0001/heatstress-jl.json")
    assert len(retried_state["attempts"]) == 2


def test_resume_allows_stale_source_and_audit_reports_it(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(campaigns, "run_process", _fake_process(failures, calls))
    output = tmp_path / "campaign"
    with pytest.raises(CampaignError):
        campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    failures.clear()
    calls.clear()

    def current() -> dict[str, str]:
        return {**SOURCE_IDENTITY, "git_commit": "d" * 40}

    assert campaigns.resume(output)["status"] == "succeeded"
    assert calls == ["heatstress-jl"]
    codes = {item["code"] for item in audit_campaign(output, source_resolver=current)["findings"]}
    assert "source-identity-differs" in codes


def test_verify_ignores_stale_source(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(campaigns, "run_process", _fake_process())
    output = tmp_path / "campaign"
    campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    assert campaigns.verify(output)["status"] == "succeeded"
    audit = audit_campaign(
        output,
        source_resolver=lambda: {**SOURCE_IDENTITY, "git_commit": "e" * 40},
    )
    assert audit["findings"][0]["code"] == "source-identity-differs"  # type: ignore[index]


def test_verify_ignores_changed_upstream_identity_but_audit_reports_it(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(campaigns, "run_process", _fake_process())
    output = tmp_path / "campaign"
    campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    original = campaigns.check_target

    def changed(target: str) -> dict[str, object]:
        checked = original(target)
        if target == "pywbgt":
            checked["upstream"] = {"kind": "package-version", "name": "pywbgt", "value": "9.9.9"}
        return checked

    assert campaigns.verify(output)["status"] == "succeeded"
    findings = audit_campaign(output, target_checker=changed)["findings"]
    assert any(item["code"] == "target-upstream-differs" for item in findings)  # type: ignore[index]


@pytest.mark.parametrize(("mode", "blocked"), [("absent", True), ("platform", False)])
def test_resume_requires_image_availability_but_not_recorded_platform(
    tmp_path: Path, monkeypatch, mode: str, blocked: bool
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    failures = {"heatstress-jl"}
    monkeypatch.setattr(campaigns, "run_process", _fake_process(failures))
    output = tmp_path / "campaign"
    with pytest.raises(CampaignError):
        campaigns.start(dataset, output, _images(), cycles=1, timeout=5)

    def inspect(reference: str) -> dict[str, object]:
        if mode == "absent":
            raise campaigns.ExecutionError("missing")
        return {
            "reference": reference,
            "resolved_id": reference,
            "platform": {**PLATFORM, "architecture": "arm64"},
        }

    monkeypatch.setattr(campaigns, "inspect_image", inspect)
    failures.clear()
    if blocked:
        with pytest.raises(CampaignError, match="unavailable"):
            campaigns.resume(output)
    else:
        assert campaigns.resume(output)["status"] == "succeeded"


def test_resume_inspects_stored_ids_without_resolving_mutable_tags(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    failures = {"heatstress-jl"}
    monkeypatch.setattr(campaigns, "run_process", _fake_process(failures))
    output = tmp_path / "campaign"
    with pytest.raises(CampaignError):
        campaigns.start(dataset, output, _images(), cycles=1, timeout=5)
    failures.clear()
    inspected: list[str] = []

    def inspect(reference: str) -> dict[str, object]:
        inspected.append(reference)
        return {"reference": reference, "resolved_id": reference, "platform": dict(PLATFORM)}

    monkeypatch.setattr(campaigns, "inspect_image", inspect)
    campaigns.resume(output)
    assert inspected == ["sha256:" + f"{3:064x}"]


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
    identity = result_store("csv").verify(output, workload=workload, cycles=1)
    assert identity["statuses"] == {"non-convergent": 1}

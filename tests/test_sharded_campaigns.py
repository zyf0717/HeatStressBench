from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from heatstressbench.app import campaigns, campaigns_sharded
from heatstressbench.app.data import sharded
from heatstressbench.app.data.sharded import CanonicalShard, TargetShard
from heatstressbench.errors import CampaignError


@dataclass(frozen=True)
class FakeDataset:
    root: Path


@dataclass(frozen=True)
class FakeShard:
    id: str
    partition: str
    ordinal: int
    candidate_rows: int


class FakeAdapter:
    schema_id = "hsb-test-sharded-v1"
    configuration_variant = "test"

    def verify_dataset(self, root: Path) -> object:
        return FakeDataset(root)

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        assert isinstance(dataset, FakeDataset)
        return {"schema_id": self.schema_id, "source_path": str(dataset.root), "token": "test"}

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
        assert isinstance(dataset, FakeDataset)
        return (
            FakeShard("part-a-1", "part-a", 1, maximum_rows),
            FakeShard("part-b-1", "part-b", 1, 1),
        )

    def shard_id(self, shard: object) -> str:
        assert isinstance(shard, FakeShard)
        return shard.id

    def shard_partition(self, shard: object) -> str:
        assert isinstance(shard, FakeShard)
        return shard.partition

    def shard_ordinal(self, shard: object) -> int:
        assert isinstance(shard, FakeShard)
        return shard.ordinal

    def shard_record(self, shard: object) -> dict[str, object]:
        assert isinstance(shard, FakeShard)
        return {
            "candidate_rows": shard.candidate_rows,
            "id": shard.id,
            "ordinal": shard.ordinal,
            "provider_cursor": f"{shard.partition}:{shard.ordinal}",
        }

    def materialize_canonical_shard(
        self, dataset: object, shard: object, output: Path
    ) -> CanonicalShard:
        raise NotImplementedError

    def project_target_shard(
        self, source: CanonicalShard, output: Path, target: str
    ) -> TargetShard:
        raise NotImplementedError


def test_generic_engine_accepts_provider_specific_shard_plans(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    shards = campaigns_sharded._execution_shards(adapter, FakeDataset(tmp_path), 37)

    assert [adapter.shard_id(shard) for shard in shards] == ["part-a-1", "part-b-1"]
    assert adapter.shard_record(shards[0])["provider_cursor"] == "part-a:1"
    assert campaigns_sharded._state_path(tmp_path, adapter, shards[0], "target") == (
        tmp_path / "state/part-a/0001/target.json"
    )


def test_generic_engine_rejects_adapter_plan_over_bound(tmp_path: Path) -> None:
    class OversizedAdapter(FakeAdapter):
        def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
            return (FakeShard("oversized", "part", 1, maximum_rows + 1),)

    with pytest.raises(CampaignError, match="execution plan differs"):
        campaigns_sharded._execution_shards(OversizedAdapter(), FakeDataset(tmp_path), 37)


def test_campaign_dispatch_uses_sharded_adapter_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeAdapter()
    expected = {"format_version": 2, "schema_id": adapter.schema_id}
    captured: dict[str, object] = {}
    monkeypatch.setattr(sharded, "adapter_for_manifest", lambda path: adapter)

    def start(*args: object, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(campaigns_sharded, "start", start)

    assert (
        campaigns.start(
            tmp_path / "dataset",
            tmp_path / "campaign",
            {},
            cycles=1,
            timeout=1,
            maximum_rows_per_shard=37,
            maximum_workers=3,
        )
        == expected
    )
    assert captured["maximum_workers"] == 3


def test_campaign_rejects_workers_for_nonsharded_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sharded, "adapter_for_manifest", lambda path: None)

    with pytest.raises(CampaignError, match="--workers requires"):
        campaigns.start(
            tmp_path / "dataset",
            tmp_path / "campaign",
            {},
            cycles=1,
            timeout=1,
            maximum_workers=2,
        )


def test_shard_affine_scheduler_bounds_and_orders_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = tuple(FakeShard(f"part-{index}", f"part-{index}", 1, 1) for index in range(4))
    metrics_lock = threading.Lock()
    first_targets = threading.Barrier(2)
    active_materializations = 0
    maximum_materializations = 0
    active_targets: dict[str, int] = {}
    maximum_targets_per_shard = 0
    active_shards: set[str] = set()
    maximum_active_shards = 0
    calls: dict[str, list[str]] = {shard.id: [] for shard in shards}
    live_temporaries = 0
    maximum_temporaries = 0

    class ExecutingAdapter(FakeAdapter):
        def materialize_canonical_shard(
            self, dataset: object, shard: object, output: Path
        ) -> CanonicalShard:
            nonlocal active_materializations, maximum_materializations
            assert isinstance(shard, FakeShard)
            with metrics_lock:
                active_materializations += 1
                maximum_materializations = max(maximum_materializations, active_materializations)
            threading.Event().wait(0.01)
            output.write_text("row_id\nrow-1\n", encoding="ascii")
            with metrics_lock:
                active_materializations -= 1
            return CanonicalShard(output, 1, 0, "a" * 64, "b" * 64, {})

    def execute_unit(
        root: Path,
        campaign: dict[str, object],
        adapter: object,
        shard: object,
        target: str,
        canonical: CanonicalShard,
        temporary: Path,
    ) -> bool:
        nonlocal maximum_targets_per_shard, maximum_active_shards
        del root, campaign, adapter
        assert isinstance(shard, FakeShard)
        assert canonical.path.is_file() and temporary.is_dir()
        with metrics_lock:
            calls[shard.id].append(target)
            active_targets[shard.id] = active_targets.get(shard.id, 0) + 1
            maximum_targets_per_shard = max(maximum_targets_per_shard, active_targets[shard.id])
            active_shards.add(shard.id)
            maximum_active_shards = max(maximum_active_shards, len(active_shards))
            first = len(calls[shard.id]) == 1
        if first and shard in shards[:2]:
            first_targets.wait(timeout=1)
        with metrics_lock:
            active_targets[shard.id] -= 1
            if active_targets[shard.id] == 0:
                active_shards.remove(shard.id)
        return True

    original_mkdtemp = campaigns_sharded.tempfile.mkdtemp
    original_rmtree = campaigns_sharded.shutil.rmtree

    def measured_mkdtemp(*args: object, **kwargs: object) -> str:
        nonlocal live_temporaries, maximum_temporaries
        path = original_mkdtemp(*args, **kwargs)
        with metrics_lock:
            live_temporaries += 1
            maximum_temporaries = max(maximum_temporaries, live_temporaries)
        return path

    def measured_rmtree(path: object, *args: object, **kwargs: object) -> None:
        nonlocal live_temporaries
        existed = Path(path).exists()
        original_rmtree(path, *args, **kwargs)
        if existed:
            with metrics_lock:
                live_temporaries -= 1

    root = tmp_path / "campaign"
    root.mkdir()
    campaign: dict[str, object] = {
        "scheduler": {
            "maximum_workers": 2,
            "mode": "shard-affine-v1",
            "timings": "operational-only",
        }
    }
    monkeypatch.setattr(campaigns_sharded, "_execute_unit", execute_unit)
    monkeypatch.setattr(campaigns_sharded.tempfile, "mkdtemp", measured_mkdtemp)
    monkeypatch.setattr(campaigns_sharded.shutil, "rmtree", measured_rmtree)
    monkeypatch.setattr(campaigns_sharded, "verify", lambda path: campaign)

    result = campaigns_sharded._execute(
        root, campaign, ExecutingAdapter(), FakeDataset(tmp_path), shards
    )

    assert result["status"] == "succeeded"
    assert maximum_materializations == 1
    assert maximum_targets_per_shard == 1
    assert maximum_active_shards == 2
    assert maximum_temporaries == 2
    assert live_temporaries == 0
    assert calls == {shard.id: list(campaigns_sharded.TARGETS) for shard in shards}


def test_unexpected_shard_failure_cancels_pending_and_cleans_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = (
        FakeShard("failure", "failure", 1, 1),
        *(FakeShard(f"pending-{index}", f"pending-{index}", 1, 1) for index in range(10)),
    )
    other_temporary_created = threading.Event()
    failure_started = threading.Event()
    active_release = threading.Event()
    materialized: list[str] = []

    class FailingAdapter(FakeAdapter):
        def materialize_canonical_shard(
            self, dataset: object, shard: object, output: Path
        ) -> CanonicalShard:
            del dataset
            assert isinstance(shard, FakeShard)
            materialized.append(shard.id)
            if shard.id == "failure":
                failure_started.set()
                threading.Timer(0.1, active_release.set).start()
                raise RuntimeError("unexpected materialization failure")
            output.write_text("row_id\nrow-1\n", encoding="ascii")
            return CanonicalShard(output, 1, 0, "a" * 64, "b" * 64, {})

    original_mkdtemp = campaigns_sharded.tempfile.mkdtemp

    def ordered_mkdtemp(*args: object, **kwargs: object) -> str:
        prefix = str(kwargs.get("prefix", ""))
        path = original_mkdtemp(*args, **kwargs)
        if "-failure-" in prefix:
            assert other_temporary_created.wait(timeout=1)
        else:
            other_temporary_created.set()
            assert failure_started.wait(timeout=1)
        return path

    def execute_unit(*args: object, **kwargs: object) -> bool:
        assert active_release.wait(timeout=1)
        return True

    root = tmp_path / "campaign"
    root.mkdir()
    campaign = {
        "scheduler": {
            "maximum_workers": 2,
            "mode": "shard-affine-v1",
            "timings": "operational-only",
        }
    }
    monkeypatch.setattr(campaigns_sharded.tempfile, "mkdtemp", ordered_mkdtemp)
    monkeypatch.setattr(campaigns_sharded, "_execute_unit", execute_unit)

    with pytest.raises(RuntimeError, match="unexpected materialization failure"):
        campaigns_sharded._execute(root, campaign, FailingAdapter(), FakeDataset(tmp_path), shards)

    assert "failure" in materialized
    assert len(materialized) < len(shards)
    assert not tuple(tmp_path.glob(f".{root.name}-*"))


def test_interrupted_shard_cleans_workspace_and_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = FakeShard("interrupted", "interrupted", 1, 1)

    class InterruptibleAdapter(FakeAdapter):
        def materialize_canonical_shard(
            self, dataset: object, shard: object, output: Path
        ) -> CanonicalShard:
            del dataset, shard
            output.write_text("row_id\nrow-1\n", encoding="ascii")
            return CanonicalShard(output, 1, 0, "a" * 64, "b" * 64, {})

    def interrupt(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt

    root = tmp_path / "campaign"
    root.mkdir()
    campaign = {
        "scheduler": {
            "maximum_workers": 1,
            "mode": "shard-affine-v1",
            "timings": "operational-only",
        }
    }
    monkeypatch.setattr(campaigns_sharded, "_execute_unit", interrupt)

    with pytest.raises(KeyboardInterrupt):
        campaigns_sharded._execute(
            root, campaign, InterruptibleAdapter(), FakeDataset(tmp_path), (shard,)
        )

    assert not tuple(tmp_path.glob(f".{root.name}-*"))

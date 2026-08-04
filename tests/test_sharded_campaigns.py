from __future__ import annotations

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
    monkeypatch.setattr(sharded, "adapter_for_manifest", lambda path: adapter)
    monkeypatch.setattr(campaigns_sharded, "start", lambda *args, **kwargs: expected)

    assert (
        campaigns.start(
            tmp_path / "dataset",
            tmp_path / "campaign",
            {},
            cycles=1,
            timeout=1,
            maximum_rows_per_shard=37,
        )
        == expected
    )

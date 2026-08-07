from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from heatstressbench.app import campaigns
from heatstressbench.app.campaigns import sharded as campaigns_sharded
from heatstressbench.app.data import sharded
from heatstressbench.app.data.sharded import MaterializedShard, TargetShard
from heatstressbench.app.wbgt.realistic import TARGETS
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
    process_safe_materialization = False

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

    def materialize_target_shards(
        self, dataset: object, shard: object, output: Path
    ) -> MaterializedShard:
        raise NotImplementedError


def _materialized(output: Path) -> MaterializedShard:
    output.mkdir(parents=True)
    output.chmod(0o777)
    workload = output / "workload.csv"
    workload.write_text("row_id\nrow-1\n", encoding="ascii")
    workload.chmod(0o444)
    target = TargetShard(workload, 1, "c" * 64)
    return MaterializedShard(1, 0, "b" * 64, {}, "a" * 64, dict.fromkeys(TARGETS, target))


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


def test_retry_closes_interrupted_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    interrupted = {
        "completed_at_utc": None,
        "failure": None,
        "measurement": None,
        "ordinal": 1,
        "started_at_utc": "2025-01-01T00:00:00Z",
    }
    previous = {"attempts": [interrupted], "status": "running"}
    monkeypatch.setattr(campaigns_sharded, "_now", lambda: "2025-01-01T00:01:00Z")

    state, attempt = campaigns_sharded._attempt_state(
        previous, FakeAdapter(), FakeShard("part-a-1", "part-a", 1, 1), "heatstress"
    )

    assert interrupted["completed_at_utc"] == "2025-01-01T00:01:00Z"
    assert interrupted["failure"] == campaigns_sharded._INTERRUPTED_ATTEMPT
    assert attempt["ordinal"] == 2
    assert attempt["started_at_utc"] == "2025-01-01T00:01:00Z"
    assert state["attempts"] == [interrupted, attempt]


def test_validation_accepts_legacy_interrupted_attempt() -> None:
    shard = FakeShard("part-a-1", "part-a", 1, 1)
    completed = {
        "completed_at_utc": "2025-01-01T00:02:00Z",
        "failure": None,
        "measurement": {
            "cleanup_returncode": None,
            "duration_ns": 1,
            "returncode": 0,
            "timed_out": False,
        },
        "ordinal": 2,
        "started_at_utc": "2025-01-01T00:01:00Z",
    }
    state = {
        "attempts": [
            {
                "completed_at_utc": None,
                "failure": None,
                "measurement": None,
                "ordinal": 1,
                "started_at_utc": "2025-01-01T00:00:00Z",
            },
            completed,
        ],
        "result": {},
        "status": "succeeded",
    }

    campaigns_sharded._validate_attempts(state, FakeAdapter(), shard, "heatstress")

    state["attempts"] = state["attempts"][:1]
    with pytest.raises(CampaignError, match="attempt history differs"):
        campaigns_sharded._validate_attempts(state, FakeAdapter(), shard, "heatstress")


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
            maximum_materializers=2,
            verification_workers=4,
        )
        == expected
    )
    assert captured["maximum_workers"] == 3
    assert captured["maximum_materializers"] == 2
    assert captured["verification_workers"] == 4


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
    with pytest.raises(CampaignError, match="--materializers requires"):
        campaigns.start(
            tmp_path / "dataset",
            tmp_path / "campaign",
            {},
            cycles=1,
            timeout=1,
            maximum_materializers=2,
        )
    with pytest.raises(CampaignError, match="--verification-workers requires"):
        campaigns.start(
            tmp_path / "dataset",
            tmp_path / "campaign",
            {},
            cycles=1,
            timeout=1,
            verification_workers=2,
        )


def test_verification_workers_bound_shards_and_preserve_result_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = tuple(FakeShard(f"part-{index}", f"part-{index}", 1, 1) for index in range(4))
    lock = threading.Lock()
    pair_started = threading.Barrier(2)
    active = 0
    maximum_active = 0
    calls: list[str] = []

    def verify_shard(
        root: Path,
        campaign: dict[str, object],
        adapter: object,
        dataset: object,
        shard: object,
    ) -> campaigns_sharded._VerifiedShard:
        nonlocal active, maximum_active
        del campaign, adapter, dataset
        assert isinstance(shard, FakeShard)
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
            calls.append(shard.id)
        if shard in shards[:2]:
            pair_started.wait(timeout=1)
        threading.Event().wait(0.01)
        with lock:
            active -= 1
        return campaigns_sharded._VerifiedShard((root / f"{shard.id}.json",), 1)

    monkeypatch.setattr(campaigns_sharded, "_verify_shard", verify_shard)
    results = campaigns_sharded._verify_shards(
        tmp_path / "campaign",
        {},
        FakeAdapter(),
        FakeDataset(tmp_path),
        shards,
        verification_workers=2,
    )

    assert maximum_active == 2
    assert sorted(calls) == sorted(shard.id for shard in shards)
    assert [result.expected_files[0].stem for result in results] == [
        shard.id for shard in shards
    ]


def test_parallel_verification_failure_is_canonical_and_cleans_workspaces(
    tmp_path: Path,
) -> None:
    shards = tuple(FakeShard(f"part-{index}", f"part-{index}", 1, 1) for index in range(4))

    class FailingVerificationAdapter(FakeAdapter):
        def materialize_target_shards(
            self, dataset: object, shard: object, output: Path
        ) -> MaterializedShard:
            del dataset
            assert isinstance(shard, FakeShard)
            output.mkdir(parents=True)
            raise RuntimeError(f"verification failure: {shard.id}")

    root = tmp_path / "campaign"
    root.mkdir()
    with pytest.raises(RuntimeError, match="verification failure: part-0"):
        campaigns_sharded._verify_shards(
            root,
            {"execution": {}, "targets": {}},
            FailingVerificationAdapter(),
            FakeDataset(tmp_path),
            shards,
            verification_workers=2,
        )

    assert not tuple(tmp_path.glob(f".{root.name}-verify-*"))


def test_shard_affine_scheduler_bounds_and_orders_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = tuple(FakeShard(f"part-{index}", f"part-{index}", 1, 1) for index in range(4))
    metrics_lock = threading.Lock()
    first_targets = threading.Barrier(2)
    execution_pair_started = threading.Event()
    later_materialization_started = threading.Event()
    active_materializations = 0
    maximum_materializations = 0
    overlap_observed = False
    active_targets: dict[str, int] = {}
    maximum_targets_per_shard = 0
    active_shards: set[str] = set()
    maximum_active_shards = 0
    calls: dict[str, list[str]] = {shard.id: [] for shard in shards}
    live_temporaries = 0
    maximum_temporaries = 0

    class ExecutingAdapter(FakeAdapter):
        def materialize_target_shards(
            self, dataset: object, shard: object, output: Path
        ) -> MaterializedShard:
            nonlocal active_materializations, maximum_materializations, overlap_observed
            assert isinstance(shard, FakeShard)
            if shard not in shards[:2]:
                assert execution_pair_started.wait(timeout=1)
            with metrics_lock:
                active_materializations += 1
                maximum_materializations = max(maximum_materializations, active_materializations)
                overlap_observed = overlap_observed or bool(active_shards)
            if shard not in shards[:2]:
                later_materialization_started.set()
            threading.Event().wait(0.01)
            with metrics_lock:
                active_materializations -= 1
            return _materialized(output)

    def execute_unit(
        root: Path,
        campaign: dict[str, object],
        adapter: object,
        shard: object,
        target: str,
        materialized: MaterializedShard,
        temporary: Path,
    ) -> bool:
        nonlocal maximum_targets_per_shard, maximum_active_shards
        del root, campaign, adapter
        assert isinstance(shard, FakeShard)
        assert materialized.targets[target].path.is_file() and temporary.is_dir()
        with metrics_lock:
            calls[shard.id].append(target)
            active_targets[shard.id] = active_targets.get(shard.id, 0) + 1
            maximum_targets_per_shard = max(maximum_targets_per_shard, active_targets[shard.id])
            active_shards.add(shard.id)
            maximum_active_shards = max(maximum_active_shards, len(active_shards))
            first = len(calls[shard.id]) == 1
        if first and shard in shards[:2]:
            first_targets.wait(timeout=1)
            execution_pair_started.set()
            assert later_materialization_started.wait(timeout=1)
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
            "maximum_materializers": 2,
            "maximum_workers": 2,
            "mode": "shard-affine-direct-csv-v2",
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
    assert maximum_materializations == 2
    assert overlap_observed
    assert maximum_targets_per_shard == 1
    assert maximum_active_shards == 2
    assert 2 <= maximum_temporaries <= 4
    assert live_temporaries == 0
    assert calls == {shard.id: list(campaigns_sharded.TARGETS) for shard in shards}


def test_saturated_execution_backpressures_parallel_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maximum_materializers = 3
    maximum_workers = 1
    shards = tuple(FakeShard(f"part-{index}", f"part-{index}", 1, 1) for index in range(20))
    metrics_lock = threading.Lock()
    bound_reached = threading.Event()
    execution_started = threading.Event()
    release_execution = threading.Event()
    materialized_count = 0
    block_first_execution = True

    class SaturatedAdapter(FakeAdapter):
        def materialize_target_shards(
            self, dataset: object, shard: object, output: Path
        ) -> MaterializedShard:
            nonlocal materialized_count
            del dataset, shard
            result = _materialized(output)
            with metrics_lock:
                materialized_count += 1
                if materialized_count == maximum_materializers + maximum_workers:
                    bound_reached.set()
            return result

    def execute_unit(*args: object, **kwargs: object) -> bool:
        nonlocal block_first_execution
        del args, kwargs
        with metrics_lock:
            should_block = block_first_execution
            block_first_execution = False
        if should_block:
            execution_started.set()
            assert release_execution.wait(timeout=5)
        return True

    root = tmp_path / "campaign"
    root.mkdir()
    campaign = {
        "scheduler": {
            "maximum_materializers": maximum_materializers,
            "maximum_workers": maximum_workers,
            "mode": "shard-affine-direct-csv-v2",
            "timings": "operational-only",
        }
    }
    monkeypatch.setattr(campaigns_sharded, "_execute_unit", execute_unit)
    monkeypatch.setattr(campaigns_sharded, "verify", lambda path: campaign)

    with ThreadPoolExecutor(max_workers=1) as coordinator:
        execution = coordinator.submit(
            campaigns_sharded._execute,
            root,
            campaign,
            SaturatedAdapter(),
            FakeDataset(tmp_path),
            shards,
        )
        try:
            assert execution_started.wait(timeout=2)
            assert bound_reached.wait(timeout=2)
            threading.Event().wait(0.1)
            with metrics_lock:
                assert materialized_count == maximum_materializers + maximum_workers
            assert len(tuple(tmp_path.glob(f".{root.name}-*"))) == (
                maximum_materializers + maximum_workers
            )
        finally:
            release_execution.set()
        assert execution.result(timeout=5)["status"] == "succeeded"

    assert not tuple(tmp_path.glob(f".{root.name}-*"))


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
        def materialize_target_shards(
            self, dataset: object, shard: object, output: Path
        ) -> MaterializedShard:
            del dataset
            assert isinstance(shard, FakeShard)
            materialized.append(shard.id)
            if shard.id == "failure":
                failure_started.set()
                threading.Timer(0.1, active_release.set).start()
                raise RuntimeError("unexpected materialization failure")
            return _materialized(output)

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
            "maximum_materializers": 2,
            "maximum_workers": 2,
            "mode": "shard-affine-direct-csv-v2",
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
        def materialize_target_shards(
            self, dataset: object, shard: object, output: Path
        ) -> MaterializedShard:
            del dataset, shard
            return _materialized(output)

    def interrupt(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt

    root = tmp_path / "campaign"
    root.mkdir()
    campaign = {
        "scheduler": {
            "maximum_materializers": 1,
            "maximum_workers": 1,
            "mode": "shard-affine-direct-csv-v2",
            "timings": "operational-only",
        }
    }
    monkeypatch.setattr(campaigns_sharded, "_execute_unit", interrupt)

    with pytest.raises(KeyboardInterrupt):
        campaigns_sharded._execute(
            root, campaign, InterruptibleAdapter(), FakeDataset(tmp_path), (shard,)
        )

    assert not tuple(tmp_path.glob(f".{root.name}-*"))

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from heatstressbench.app.data import sharded
from heatstressbench.app.data.sharded import MaterializedShard, PreparedDataset, TargetShard
from heatstressbench.app.run import engine as runs_sharded
from heatstressbench.app.run.engine import attempts as run_attempts
from heatstressbench.app.run.engine import execution as run_execution
from heatstressbench.app.run.engine import planning as run_planning
from heatstressbench.app.run.engine import validation as run_validation
from heatstressbench.app.run.state import initialize as initialize_state
from heatstressbench.app.run.state import read_run_state
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.app.wind import CONFIGURABLE_WIND_TERRAIN_TARGETS
from heatstressbench.errors import RunError
from heatstressbench.framework import execution as framework_execution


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
        self,
        dataset: object,
        shard: object,
        output: Path,
        targets: tuple[str, ...],
        wind_heights: object = None,
    ) -> MaterializedShard:
        raise NotImplementedError


def _prepared(adapter: FakeAdapter, dataset: FakeDataset) -> PreparedDataset:
    return PreparedDataset(
        dataset.root,
        adapter,
        dataset,
        adapter.dataset_identity(dataset),
        {"method": "test", "scope": {"kind": "complete"}},
    )


def _materialized(output: Path, targets: tuple[str, ...] = TARGETS) -> MaterializedShard:
    output.mkdir(parents=True)
    output.chmod(0o777)
    workload = output / "workload.csv"
    workload.write_text("row_id\nrow-1\n", encoding="ascii")
    workload.chmod(0o444)
    target = TargetShard(workload, 1, "c" * 64)
    return MaterializedShard(1, 0, "b" * 64, {}, "a" * 64, dict.fromkeys(targets, target))


def _run_definition(maximum_materializers: int, maximum_workers: int) -> dict[str, object]:
    return {
        "execution": {
            "target_order": list(TARGETS),
            "wind_height_m": dict.fromkeys(TARGETS, 10),
            "wind_terrain": {
                target: "urban"
                for target in TARGETS
                if target
                in {
                    "argonne-liljegren-c",
                    "heatmetrics",
                    "heatstress-jl",
                    "kwodzicki-pywbgt",
                    "lwbgt",
                    "mdljts-wbgt",
                }
            },
        },
        "scheduler": {
            "maximum_materializers": maximum_materializers,
            "maximum_workers": maximum_workers,
            "mode": "shard-affine",
            "timings": "operational-only",
        },
    }


def _initialize_run(root: Path) -> None:
    root.mkdir()
    initialize_state(root, "run-test")


def test_generic_engine_accepts_provider_specific_shard_plans(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    shards = run_planning.execution_shards(adapter, FakeDataset(tmp_path), 37)

    assert [adapter.shard_id(shard) for shard in shards] == ["part-a-1", "part-b-1"]
    assert adapter.shard_record(shards[0])["provider_cursor"] == "part-a:1"
    assert run_planning.state_key(adapter, shards[0], "target") == "part-a-1::target"


def test_generic_engine_rejects_adapter_plan_over_bound(tmp_path: Path) -> None:
    class OversizedAdapter(FakeAdapter):
        def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
            return (FakeShard("oversized", "part", 1, maximum_rows + 1),)

    with pytest.raises(RunError, match="execution plan differs"):
        run_planning.execution_shards(OversizedAdapter(), FakeDataset(tmp_path), 37)


def test_retry_closes_interrupted_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    interrupted = {
        "completed_at_utc": None,
        "failure": None,
        "measurement": None,
        "ordinal": 1,
        "started_at_utc": "2025-01-01T00:00:00Z",
    }
    previous = {"attempts": [interrupted], "status": "running"}
    monkeypatch.setattr(run_attempts, "now", lambda: "2025-01-01T00:01:00Z")

    state, attempt = run_attempts.attempt_state(
        previous, FakeAdapter(), FakeShard("part-a-1", "part-a", 1, 1), "heatstress"
    )

    assert interrupted["completed_at_utc"] == "2025-01-01T00:01:00Z"
    assert interrupted["failure"] == run_attempts.INTERRUPTED_ATTEMPT
    assert attempt["ordinal"] == 2
    assert attempt["started_at_utc"] == "2025-01-01T00:01:00Z"
    assert state["attempts"] == [interrupted, attempt]


def test_validation_rejects_unclosed_prior_attempt() -> None:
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

    with pytest.raises(RunError, match="attempt history differs"):
        run_validation.validate_attempts(state, FakeAdapter(), shard, "heatstress")

    state["attempts"] = state["attempts"][:1]
    with pytest.raises(RunError, match="attempt history differs"):
        run_validation.validate_attempts(state, FakeAdapter(), shard, "heatstress")


def test_preparation_rejects_dataset_without_registered_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sharded, "adapter_for_manifest", lambda path: None)

    with pytest.raises(RunError, match="supported sharded schema"):
        sharded.prepare_dataset(tmp_path / "dataset")


def test_run_engine_rejects_raw_dataset_path(tmp_path: Path) -> None:
    with pytest.raises(RunError, match="requires a prepared dataset"):
        runs_sharded.start(  # type: ignore[arg-type]
            tmp_path / "dataset",
            tmp_path / "run",
            {},
            cycles=1,
            timeout=1,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )


def test_explicit_verification_workers_bound_shards_and_preserve_result_order(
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
        run: dict[str, object],
        adapter: object,
        dataset: object,
        shard: object,
        urban_mask: object = None,
    ) -> object:
        nonlocal active, maximum_active
        del run, adapter, dataset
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
        return SimpleNamespace(shard_id=shard.id, succeeded=1)

    monkeypatch.setattr(run_validation, "verify_shard", verify_shard)
    results = run_validation.verify_shards(
        tmp_path / "run",
        {},
        FakeAdapter(),
        FakeDataset(tmp_path),
        shards,
        workers=2,
    )

    assert maximum_active == 2
    assert sorted(calls) == sorted(shard.id for shard in shards)
    assert [result.shard_id for result in results] == [shard.id for shard in shards]


def test_automatic_verification_workers_are_cpu_and_shard_bounded(monkeypatch) -> None:
    monkeypatch.setattr(run_validation.os, "cpu_count", lambda: 8)

    assert run_validation._resolve_workers(None, 3) == 3
    assert run_validation._resolve_workers(None, 12) == 8
    assert run_validation._resolve_workers(2, 12) == 2
    with pytest.raises(RunError, match="must be positive"):
        run_validation._resolve_workers(0, 12)


def test_parallel_verification_failure_is_canonical_and_cleans_workspaces(
    tmp_path: Path,
) -> None:
    shards = tuple(FakeShard(f"part-{index}", f"part-{index}", 1, 1) for index in range(4))

    class FailingVerificationAdapter(FakeAdapter):
        def materialize_target_shards(
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del dataset, targets, wind_heights
            assert isinstance(shard, FakeShard)
            output.mkdir(parents=True)
            raise RuntimeError(f"verification failure: {shard.id}")

    root = tmp_path / "run"
    root.mkdir()
    with pytest.raises(RuntimeError, match="verification failure: part-0"):
        run_validation.verify_shards(
            root,
            {
                "execution": {
                    "result_format": "csv",
                    "target_order": list(TARGETS),
                    "wind_height_m": dict.fromkeys(TARGETS, 10),
                    "wind_terrain": {
                        target: "urban"
                        for target in TARGETS
                        if target
                        in {
                            "argonne-liljegren-c",
                            "heatmetrics",
                            "heatstress-jl",
                            "kwodzicki-pywbgt",
                            "lwbgt",
                            "mdljts-wbgt",
                        }
                    },
                },
                "targets": {},
            },
            FailingVerificationAdapter(),
            FakeDataset(tmp_path),
            shards,
            workers=2,
        )

    assert not tuple(tmp_path.glob(f".{root.name}-verify-*"))


def test_shard_affine_scheduler_bounds_and_orders_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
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
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del wind_heights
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
            return _materialized(output, targets)

    def execute_unit(
        root: Path,
        run: dict[str, object],
        adapter: object,
        shard: object,
        target: str,
        materialized: MaterializedShard,
        temporary: Path,
    ) -> bool:
        nonlocal maximum_targets_per_shard, maximum_active_shards
        del root, run, adapter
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

    original_mkdtemp = run_execution.tempfile.mkdtemp
    original_rmtree = framework_execution.shutil.rmtree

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

    root = tmp_path / "run"
    _initialize_run(root)
    run = _run_definition(2, 2)
    monkeypatch.setattr(run_execution, "execute_unit", execute_unit)
    monkeypatch.setattr(run_execution.tempfile, "mkdtemp", measured_mkdtemp)
    monkeypatch.setattr(framework_execution.shutil, "rmtree", measured_rmtree)
    monkeypatch.setattr(run_execution, "seal_verification_coverage", lambda *_args: {})

    adapter = ExecutingAdapter()
    result = run_execution.execute(root, run, _prepared(adapter, FakeDataset(tmp_path)), shards)

    assert result["status"] == "succeeded"
    assert maximum_materializations == 2
    assert overlap_observed
    assert maximum_targets_per_shard == 1
    assert maximum_active_shards == 2
    assert 2 <= maximum_temporaries <= 4
    assert live_temporaries == 0
    assert calls == {shard.id: list(TARGETS) for shard in shards}
    progress = capsys.readouterr().err
    assert "Run plan: 4 pending shards, 44 pending target units" in progress
    assert progress.count("[materialized ") == 1
    assert progress.count("[shards ") == 4
    assert "[targets " not in progress
    assert progress.endswith("Shard execution complete: 4/4\n")
    events = [
        json.loads(line) for line in (root / "operational-timings.jsonl").read_text().splitlines()
    ]
    summary = [event for event in events if event["phase"] == "scheduler_summary"]
    assert len(summary) == 1
    assert summary[0]["maximum_materializers_configured"] == 2
    assert summary[0]["maximum_workers_configured"] == 2
    assert summary[0]["max_materializing"] <= 2
    assert summary[0]["max_executing"] <= 2
    assert summary[0]["max_prepared_waiting"] <= 2


def test_small_run_reports_target_progress(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = FakeShard("part-1", "part-1", 1, 1)

    class ExecutingAdapter(FakeAdapter):
        def materialize_target_shards(
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del dataset, shard, wind_heights
            return _materialized(output, targets)

    root = tmp_path / "run"
    _initialize_run(root)
    run = _run_definition(1, 1)
    monkeypatch.setattr(run_execution, "execute_unit", lambda *_args: True)
    monkeypatch.setattr(run_execution, "seal_verification_coverage", lambda *_args: {})

    adapter = ExecutingAdapter()
    run_execution.execute(root, run, _prepared(adapter, FakeDataset(tmp_path)), (shard,))

    progress = capsys.readouterr().err
    assert progress.count("[targets ") == len(TARGETS)
    assert f"[targets 1/{len(TARGETS)}] part-1/{TARGETS[0]}: complete" in progress
    assert f"[targets {len(TARGETS)}/{len(TARGETS)}] part-1/{TARGETS[-1]}: complete" in progress


def test_slow_shard_reports_heartbeat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = FakeShard("slow", "slow", 1, 1)
    first_target = True

    class ExecutingAdapter(FakeAdapter):
        def materialize_target_shards(
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del dataset, shard, wind_heights
            return _materialized(output, targets)

    def execute_unit(*_args: object) -> bool:
        nonlocal first_target
        if first_target:
            first_target = False
            threading.Event().wait(0.05)
        return True

    root = tmp_path / "run"
    _initialize_run(root)
    run = _run_definition(1, 1)
    monkeypatch.setattr(run_execution, "_PROGRESS_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(run_execution, "execute_unit", execute_unit)
    monkeypatch.setattr(run_execution, "seal_verification_coverage", lambda *_args: {})

    adapter = ExecutingAdapter()
    run_execution.execute(root, run, _prepared(adapter, FakeDataset(tmp_path)), (shard,))

    progress = capsys.readouterr().err
    assert "[run] 0/1 shards complete; 1 running, 0 materializing" in progress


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
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del wind_heights
            nonlocal materialized_count
            del dataset, shard
            result = _materialized(output, targets)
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

    root = tmp_path / "run"
    _initialize_run(root)
    run = _run_definition(maximum_materializers, maximum_workers)
    monkeypatch.setattr(run_execution, "execute_unit", execute_unit)
    monkeypatch.setattr(run_execution, "seal_verification_coverage", lambda *_args: {})
    adapter = SaturatedAdapter()

    with ThreadPoolExecutor(max_workers=1) as coordinator:
        execution = coordinator.submit(
            run_execution.execute,
            root,
            run,
            _prepared(adapter, FakeDataset(tmp_path)),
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
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del dataset, wind_heights
            assert isinstance(shard, FakeShard)
            materialized.append(shard.id)
            if shard.id == "failure":
                failure_started.set()
                threading.Timer(0.1, active_release.set).start()
                raise RuntimeError("unexpected materialization failure")
            return _materialized(output, targets)

    original_mkdtemp = run_execution.tempfile.mkdtemp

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

    root = tmp_path / "run"
    _initialize_run(root)
    run = _run_definition(2, 2)
    monkeypatch.setattr(run_execution.tempfile, "mkdtemp", ordered_mkdtemp)
    monkeypatch.setattr(run_execution, "execute_unit", execute_unit)

    with pytest.raises(RuntimeError, match="unexpected materialization failure"):
        adapter = FailingAdapter()
        run_execution.execute(root, run, _prepared(adapter, FakeDataset(tmp_path)), shards)

    assert "failure" in materialized
    assert len(materialized) < len(shards)
    assert not tuple(tmp_path.glob(f".{root.name}-*"))


def test_interrupted_shard_cleans_workspace_and_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = FakeShard("interrupted", "interrupted", 1, 1)

    class InterruptibleAdapter(FakeAdapter):
        def materialize_target_shards(
            self,
            dataset: object,
            shard: object,
            output: Path,
            targets: tuple[str, ...],
            wind_heights: object = None,
        ) -> MaterializedShard:
            del dataset, shard, wind_heights
            return _materialized(output, targets)

    def interrupt(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt

    root = tmp_path / "run"
    _initialize_run(root)
    run = _run_definition(1, 1)
    monkeypatch.setattr(run_execution, "execute_unit", interrupt)

    with pytest.raises(KeyboardInterrupt):
        adapter = InterruptibleAdapter()
        run_execution.execute(root, run, _prepared(adapter, FakeDataset(tmp_path)), (shard,))

    assert not tuple(tmp_path.glob(f".{root.name}-*"))
    state = read_run_state(root)
    assert state["phase"] == "failed"
    assert state["finished_at_utc"] is not None
    assert state["execution"] == {
        "completed_at_utc": state["finished_at_utc"],
        "failure": "KeyboardInterrupt",
        "status": "failed",
    }

from __future__ import annotations

import importlib.util
from argparse import Namespace
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from heatstressbench.app.data.sharded import MaterializedShard, TargetShard


def _script() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts/benchmark_era5_materialization.py"
    specification = importlib.util.spec_from_file_location("benchmark_era5_materialization", path)
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


benchmark_script = _script()


@dataclass(frozen=True)
class FakeShard:
    id: str = "2025-01-01-0001"


class FakeAdapter:
    def verify_dataset(self, root: Path) -> object:
        return root

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        return {"schema_id": "fake-era5", "source_path": str(dataset)}

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
        del dataset
        assert maximum_rows == 1_000_000
        return (FakeShard(),)

    def shard_id(self, shard: object) -> str:
        assert isinstance(shard, FakeShard)
        return shard.id

    def shard_record(self, shard: object) -> dict[str, object]:
        assert isinstance(shard, FakeShard)
        return {"candidate_rows": 24, "id": shard.id}

    def materialize_target_shards(
        self,
        dataset: object,
        shard: object,
        output: Path,
        targets: tuple[str, ...] | None = None,
        wind_heights: object = None,
    ) -> MaterializedShard:
        del dataset, shard, targets, wind_heights
        output.mkdir(parents=True)
        paths = {
            name: output / f"{name}.csv"
            for name in ("heatstress", "base", "julia", "kwodzicki-pywbgt")
        }
        targets = {
            "heatstress": "heatstress",
            "heatstress-r": "base",
            "heatstress-jl": "julia",
            "argonne-liljegren-c": "base",
            "thermofeel": "base",
            "kwodzicki-pywbgt": "kwodzicki-pywbgt",
        }
        workloads = {}
        for ordinal, (name, path) in enumerate(paths.items(), 1):
            path.write_text(f"row_id\nrow-{ordinal}\n", encoding="ascii")
            workloads[name] = TargetShard(path, 23, str(ordinal) * 64)
        return MaterializedShard(
            23,
            1,
            "a" * 64,
            {"missing-source-value": 1},
            "b" * 64,
            {target: workloads[name] for target, name in targets.items()},
            {name: 1 for name in benchmark_script.EXPECTED_MATERIALIZATION_TIMINGS},
        )


def test_benchmark_measures_four_physical_workloads_and_cleans(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    work_root = tmp_path / "work"
    adapter = FakeAdapter()
    source = {
        "git_commit": "c" * 40,
        "source": "git",
        "source_state": "clean",
        "version": "test",
    }
    monkeypatch.setattr(benchmark_script, "adapter_for_manifest", lambda path: adapter)
    monkeypatch.setattr(benchmark_script, "resolve_source_identity", lambda: source)

    result = benchmark_script.benchmark(
        Namespace(
            dataset=dataset,
            keep_output=False,
            maximum_rows_per_shard=1_000_000,
            repetitions=2,
            shard_id=None,
            work_root=work_root,
        )
    )

    assert result["environment"]["source"] == source  # type: ignore[index]
    assert result["dataset"]["verification_duration_s"] >= 0  # type: ignore[index]
    assert len(result["runs"]) == 2  # type: ignore[arg-type]
    for run in result["runs"]:  # type: ignore[union-attr]
        assert run["candidate_rows"] == 24
        assert run["accepted_rows"] == 23
        assert len(run["physical_workloads"]) == 4
        assert run["workspace"] is None
        assert set(run["phase_timings_ns"]) == benchmark_script.EXPECTED_MATERIALIZATION_TIMINGS
        assert run["cleanup_duration_s"] >= 0
        base = next(item for item in run["physical_workloads"] if item["path"] == "base.csv")
        assert base["targets"] == ["argonne-liljegren-c", "heatstress-r", "thermofeel"]
    assert not tuple(work_root.iterdir())
    assert set(result["benchmark_timings_s"]) == {
        "dataset_verification",
        "metadata_collection",
        "shard_planning",
        "work_root_setup",
    }


def test_parser_uses_run_shard_bound_name() -> None:
    arguments = benchmark_script.parser().parse_args(
        ["dataset", "--work-root", "work", "--max-rows-per-shard", "48"]
    )

    assert arguments.maximum_rows_per_shard == 48

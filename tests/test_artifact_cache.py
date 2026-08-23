from __future__ import annotations

import copy
from pathlib import Path

import pytest

from heatstressbench.app.run import evidence
from heatstressbench.framework.records import canonical_json, sha256_file


def _state(root: Path) -> dict[str, object]:
    files = {
        "result-manifest.json": b"{}\n",
        "results.parquet": b"parquet-content",
    }
    for relative, content in files.items():
        (root / relative).write_bytes(content)
    return {
        "result": {
            "artifacts": [
                {
                    "path": relative,
                    "role": "manifest" if relative.endswith(".json") else "results",
                    "sha256": sha256_file(root / relative),
                    "size_bytes": len(content),
                }
                for relative, content in files.items()
            ]
        }
    }


def test_fast_cache_check_uses_identity_and_size_without_rehashing(
    tmp_path: Path, monkeypatch
) -> None:
    state = _state(tmp_path)
    monkeypatch.setattr(
        evidence,
        "sha256_file",
        lambda _path: pytest.fail("current artifact cache checks must not rehash"),
    )

    assert evidence.cached_artifacts_present(tmp_path, state)
    result = tmp_path / "results.parquet"
    result.write_bytes(b"changed-content")
    assert result.stat().st_size == len(b"parquet-content")
    assert evidence.cached_artifacts_present(tmp_path, state)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "resized",
        "duplicate",
        "unsafe",
        "bad-digest",
        "missing-size",
        "missing-manifest",
        "missing-inventory",
    ],
)
def test_fast_cache_check_rejects_invalid_current_artifact_inventory(
    tmp_path: Path, case: str
) -> None:
    state = _state(tmp_path)
    changed = copy.deepcopy(state)
    artifacts = changed["result"]["artifacts"]  # type: ignore[index]
    assert isinstance(artifacts, list)
    if case == "missing":
        (tmp_path / "results.parquet").unlink()
    elif case == "resized":
        (tmp_path / "results.parquet").write_bytes(b"resized")
    elif case == "duplicate":
        artifacts.append(copy.deepcopy(artifacts[-1]))
    elif case == "unsafe":
        artifacts[-1]["path"] = "../results.parquet"
    elif case == "bad-digest":
        artifacts[-1]["sha256"] = "not-a-sha256"
    elif case == "missing-size":
        artifacts[-1].pop("size_bytes")
    elif case == "missing-manifest":
        artifacts.pop(0)
    else:
        changed["result"].pop("artifacts")  # type: ignore[union-attr]

    assert not evidence.cached_artifacts_present(tmp_path, changed)


def test_fast_cache_check_rejects_symlinked_artifact(tmp_path: Path, symlink_or_skip) -> None:
    state = _state(tmp_path)
    result = tmp_path / "results.parquet"
    content = result.read_bytes()
    result.unlink()
    real = tmp_path / "real.parquet"
    real.write_bytes(content)
    symlink_or_skip(result, real)

    assert not evidence.cached_artifacts_present(tmp_path, state)


def test_committed_artifact_check_uses_manifest_structure_without_rehashing(
    tmp_path: Path, monkeypatch
) -> None:
    result = tmp_path / "results.parquet"
    result.write_bytes(b"parquet")
    manifest = {
        "artifacts": [
            {
                "path": "results.parquet",
                "role": "results",
                "sha256": sha256_file(result),
                "size_bytes": result.stat().st_size,
            }
        ],
        "configuration_sha256": "c" * 64,
        "cycles": 1,
        "image_id": "sha256:" + "1" * 64,
        "target_id": "target",
    }
    (tmp_path / "result-manifest.json").write_bytes(canonical_json(manifest))
    run = {
        "execution": {"cycles": 1, "result_format": "parquet"},
        "targets": {
            "target": {
                "configuration": {"sha256": "c" * 64},
                "image": {"resolved_id": "sha256:" + "1" * 64},
            }
        },
    }
    monkeypatch.setattr(
        evidence,
        "sha256_file",
        lambda _path: pytest.fail("structural resume checks must not rehash"),
    )

    assert evidence.committed_artifacts_present(tmp_path, run, "target")
    result.write_bytes(b"changed")
    assert evidence.committed_artifacts_present(tmp_path, run, "target")
    result.write_bytes(b"different-size")
    assert not evidence.committed_artifacts_present(tmp_path, run, "target")


def test_committed_artifact_check_rejects_identity_mismatch(tmp_path: Path) -> None:
    result = tmp_path / "results.parquet"
    result.write_bytes(b"parquet")
    manifest = {
        "artifacts": [
            {
                "path": "results.parquet",
                "sha256": sha256_file(result),
                "size_bytes": result.stat().st_size,
            }
        ],
        "configuration_sha256": "wrong",
        "cycles": 1,
        "image_id": "sha256:" + "1" * 64,
        "target_id": "target",
    }
    (tmp_path / "result-manifest.json").write_bytes(canonical_json(manifest))
    run = {
        "execution": {"cycles": 1, "result_format": "parquet"},
        "targets": {
            "target": {
                "configuration": {"sha256": "c" * 64},
                "image": {"resolved_id": "sha256:" + "1" * 64},
            }
        },
    }

    assert not evidence.committed_artifacts_present(tmp_path, run, "target")

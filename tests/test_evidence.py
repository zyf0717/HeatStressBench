from __future__ import annotations

from pathlib import Path

import pytest

from heatstressbench.errors import RecordError
from heatstressbench.framework.evidence import EvidenceStore


def test_records_pins_closure_and_mutation_detection(tmp_path: Path) -> None:
    artifact = tmp_path / "result.txt"
    artifact.write_text("first\n", encoding="utf-8")
    store = EvidenceStore(tmp_path / "evidence")
    source = store.create_record(
        kind="data",
        method="test-v1",
        subject={"input": "generated"},
        artifacts={"output": artifact},
    )
    derived = store.create_record(
        kind="run", method="test-v1", subject={}, dependencies=[str(source["id"])]
    )
    pin = store.pin(f"record:{derived['id']}", "baseline")
    assert [item["id"] for item in pin["records"]][-1] == derived["id"]
    assert store.pin(f"record:{derived['id']}", "baseline") == pin
    with pytest.raises(RecordError, match="different evidence"):
        store.pin(f"record:{source['id']}", "baseline")

    retained = store.record_path(str(source["id"])) / "artifacts/output"
    retained.write_text("mutated\n", encoding="utf-8")
    with pytest.raises(RecordError, match="artifacts differ"):
        store.verify("pin:baseline")


def test_failed_terminal_observations_can_be_pinned(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / "evidence")
    record = store.create_record(
        kind="run", method="test-v1", subject={}, status="failed", failures=["visible"]
    )
    assert record["status"] == "failed"
    assert store.pin(f"record:{record['id']}", "failed-run")["root_record"] == record["id"]

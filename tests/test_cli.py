from __future__ import annotations

import json
from pathlib import Path

from heatstressbench.app.cli import main


def _payload(capsys) -> dict[str, object]:
    return json.loads(capsys.readouterr().out)


def test_default_evidence_and_no_evidence(tmp_path: Path, capsys) -> None:
    evidence = tmp_path / "evidence"
    bundle = tmp_path / "bundle"
    assert (
        main(["--evidence-root", str(evidence), "data", "build", "generator-n", str(bundle)]) == 0
    )
    result = _payload(capsys)
    assert str(result["record"]).startswith("record:data-build-")
    assert list((evidence / "records").glob("data-build-*"))

    second = tmp_path / "without-evidence"
    unused = tmp_path / "unused"
    assert (
        main(
            [
                "--evidence-root",
                str(unused),
                "data",
                "build",
                "generator-n",
                str(second),
                "--no-evidence",
            ]
        )
        == 0
    )
    assert "record" not in _payload(capsys)
    assert not unused.exists()


def test_failed_operation_records_failure(tmp_path: Path, capsys) -> None:
    evidence = tmp_path / "evidence"
    unavailable = tmp_path / "missing"
    assert (
        main(
            [
                "--evidence-root",
                str(evidence),
                "data",
                "verify",
                "generator-n",
                str(unavailable),
            ]
        )
        == 2
    )
    assert _payload(capsys)["type"] == "BundleError"
    failed = list((evidence / "records").glob("data-verification-*"))
    assert len(failed) == 1
    record = json.loads((failed[0] / "record.json").read_text())
    assert record["status"] == "failed" and record["failures"]


def test_pin_flag_implies_evidence(tmp_path: Path, capsys) -> None:
    evidence = tmp_path / "evidence"
    assert (
        main(
            [
                "--evidence-root",
                str(evidence),
                "data",
                "build",
                "generator-n",
                str(tmp_path / "bundle"),
                "--pin",
                "generator",
            ]
        )
        == 0
    )
    result = _payload(capsys)
    assert (evidence / "pins/generator.json").is_file()
    assert main(["--evidence-root", str(evidence), "evidence", "verify", "pin:generator"]) == 0
    assert _payload(capsys)["root_record"] == str(result["record"]).removeprefix("record:")

"""Small, local, directory-backed evidence store."""

from __future__ import annotations

import importlib.metadata
import os
import platform
import re
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import heatstressbench
from heatstressbench.errors import RecordError
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    file_inventory,
    read_object,
    safe_relative,
    sha256_bytes,
    sha256_file,
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _record_id(kind: str) -> str:
    compact = _now().replace("-", "").replace(":", "")
    return f"{kind}-{compact}-{uuid.uuid4().hex[:8]}"


def _pin_name(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value) is None:
        raise RecordError(f"invalid pin name: {value}")
    return value


class EvidenceStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.records = self.root / "records"
        self.pins = self.root / "pins"
        self.work = self.root.parent / "work"

    def initialize(self) -> None:
        self.records.mkdir(parents=True, exist_ok=True)
        self.pins.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)

    def record_path(self, record_id: str) -> Path:
        safe_relative(record_id)
        return self.records / record_id

    def resolve(self, reference: str) -> str:
        kind, separator, value = reference.partition(":")
        if not separator or not value:
            raise RecordError("evidence reference must be record:<id> or pin:<name>")
        if kind == "record":
            if not (self.record_path(value) / "record.json").is_file():
                raise RecordError(f"evidence record is unavailable: {value}")
            return value
        if kind == "pin":
            pin = read_object(self.pins / f"{_pin_name(value)}.json")
            record_id = pin.get("root_record")
            if not isinstance(record_id, str):
                raise RecordError(f"pin root is invalid: {value}")
            return record_id
        raise RecordError(f"unsupported evidence reference: {reference}")

    def create_record(
        self,
        *,
        kind: str,
        method: str,
        subject: dict[str, object],
        artifacts: dict[str, Path] | None = None,
        dependencies: list[str] | None = None,
        status: str = "succeeded",
        failures: list[str] | None = None,
        limitations: list[str] | None = None,
        retention: dict[str, object] | None = None,
        include_software: bool = True,
    ) -> dict[str, object]:
        self.initialize()
        if status not in {"succeeded", "failed"}:
            raise RecordError("terminal evidence status must be succeeded or failed")
        record_id = _record_id(kind)
        staging = self.root / "tmp" / record_id
        destination = self.record_path(record_id)
        if staging.exists() or destination.exists():
            raise RecordError(f"evidence destination already exists: {record_id}")
        staging.mkdir(parents=True)
        try:
            artifact_root = staging / "artifacts"
            for name, source in sorted((artifacts or {}).items()):
                relative = safe_relative(name)
                resolved_source = source.resolve()
                if resolved_source == self.root or self.root.is_relative_to(resolved_source):
                    raise RecordError("an evidence artifact cannot contain the evidence store")
                target = artifact_root / relative
                if source.is_dir():
                    shutil.copytree(source, target)
                elif source.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                else:
                    raise RecordError(f"artifact is unavailable: {source}")
            dependency_ids = list(dict.fromkeys(dependencies or []))
            if include_software and kind != "software":
                dependency_ids.insert(0, self.ensure_software_record())
            record: dict[str, object] = {
                "artifacts": file_inventory(artifact_root) if artifact_root.exists() else [],
                "created_at_utc": _now(),
                "dependencies": dependency_ids,
                "exploratory": True,
                "failures": failures or [],
                "format_version": 1,
                "id": record_id,
                "kind": kind,
                "limitations": limitations or [],
                "method": method,
                "retention": retention or {"local": True},
                "runtime": {
                    "cwd": os.getcwd(),
                    "machine": platform.machine(),
                    "platform": platform.platform(),
                    "python": sys.version.split()[0],
                },
                "status": status,
                "subject": subject,
            }
            atomic_write(staging / "record.json", canonical_json(record))
            destination.parent.mkdir(parents=True, exist_ok=True)
            staging.replace(destination)
            return record
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def ensure_software_record(self) -> str:
        package = Path(heatstressbench.__file__).resolve().parent
        inventory = [
            item
            for item in file_inventory(package)
            if "__pycache__" not in Path(str(item["path"])).parts
            and not str(item["path"]).endswith((".pyc", ".pyo"))
        ]
        identity = {
            "files": inventory,
            "python": sys.version.split()[0],
            "version": importlib.metadata.version("heatstressbench"),
        }
        digest = sha256_bytes(canonical_json(identity))
        record_id = f"software-{digest}"
        destination = self.record_path(record_id)
        if destination.is_dir():
            return record_id
        staging = self.root / "tmp" / record_id
        try:
            shutil.copytree(
                package,
                staging / "artifacts" / "application",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            record = {
                "artifacts": file_inventory(staging / "artifacts"),
                "created_at_utc": _now(),
                "dependencies": [],
                "exploratory": True,
                "failures": [],
                "format_version": 1,
                "id": record_id,
                "kind": "software",
                "limitations": [],
                "method": "installed-application-snapshot-v1",
                "retention": {"local": True},
                "runtime": {
                    "machine": platform.machine(),
                    "platform": platform.platform(),
                    "python": sys.version.split()[0],
                },
                "status": "succeeded",
                "subject": identity,
            }
            atomic_write(staging / "record.json", canonical_json(record))
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                staging.replace(destination)
            except FileExistsError:
                shutil.rmtree(staging, ignore_errors=True)
            return record_id
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def verify_record(self, record_id: str) -> dict[str, object]:
        root = self.record_path(record_id)
        record_path = root / "record.json"
        record = read_object(record_path)
        if record.get("format_version") != 1 or record.get("id") != record_id:
            raise RecordError(f"evidence record identity differs: {record_id}")
        expected = record.get("artifacts")
        if not isinstance(expected, list):
            raise RecordError(f"evidence artifact inventory is invalid: {record_id}")
        actual = file_inventory(root / "artifacts") if (root / "artifacts").exists() else []
        if expected != actual:
            raise RecordError(f"evidence artifacts differ: {record_id}")
        dependencies = record.get("dependencies")
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) for item in dependencies
        ):
            raise RecordError(f"evidence dependencies are invalid: {record_id}")
        return record

    def closure(self, root_id: str) -> list[dict[str, str]]:
        ordered: list[dict[str, str]] = []
        visited: set[str] = set()
        active: set[str] = set()

        def visit(record_id: str) -> None:
            if record_id in active:
                raise RecordError(f"evidence dependency cycle includes: {record_id}")
            if record_id in visited:
                return
            active.add(record_id)
            record = self.verify_record(record_id)
            for dependency in record["dependencies"]:
                visit(dependency)
            active.remove(record_id)
            visited.add(record_id)
            ordered.append(
                {
                    "id": record_id,
                    "record_sha256": sha256_file(self.record_path(record_id) / "record.json"),
                }
            )

        visit(root_id)
        return ordered

    def pin(self, reference: str, name: str) -> dict[str, object]:
        self.initialize()
        _pin_name(name)
        root_id = self.resolve(reference)
        pin = {
            "created_at_utc": _now(),
            "exploratory": True,
            "format_version": 1,
            "name": name,
            "records": self.closure(root_id),
            "root_record": root_id,
        }
        path = self.pins / f"{name}.json"
        content = canonical_json(pin)
        if path.exists():
            existing = read_object(path)
            comparable = dict(pin)
            comparable["created_at_utc"] = existing.get("created_at_utc")
            if canonical_json(comparable) == path.read_bytes():
                return existing
            raise RecordError(f"pin name already refers to different evidence: {name}")
        atomic_write(path, content)
        return pin

    def verify(self, reference: str) -> dict[str, object]:
        root_id = self.resolve(reference)
        closure = self.closure(root_id)
        if reference.startswith("pin:"):
            name = reference.removeprefix("pin:")
            pin = read_object(self.pins / f"{_pin_name(name)}.json")
            if pin.get("records") != closure or pin.get("root_record") != root_id:
                raise RecordError(f"pin closure differs: {name}")
        unavailable: list[dict[str, object]] = []
        for item in closure:
            record = self.verify_record(item["id"])
            retention = record.get("retention")
            if isinstance(retention, dict):
                declared = retention.get("unavailable_external", [])
                if isinstance(declared, list):
                    unavailable.extend(value for value in declared if isinstance(value, dict))
        return {
            "exploratory": True,
            "records": closure,
            "root_record": root_id,
            "unavailable_external": unavailable,
        }

    def list_records(self) -> list[dict[str, object]]:
        self.initialize()
        return [
            self.verify_record(path.name)
            for path in sorted(self.records.iterdir())
            if path.is_dir()
        ]

    def list_pins(self) -> list[dict[str, object]]:
        self.initialize()
        return [read_object(path) for path in sorted(self.pins.glob("*.json"))]

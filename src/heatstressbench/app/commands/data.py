"""Dataset and catalogue command handlers."""

from __future__ import annotations

import argparse
import calendar
from datetime import datetime
from pathlib import Path

from heatstressbench.app.catalog import describe, ids, load
from heatstressbench.app.commands.common import emit
from heatstressbench.app.data.service import BuildInputs
from heatstressbench.app.data.service import provider as data_provider
from heatstressbench.app.registry import manifest_provider
from heatstressbench.app.targets.versions import listed_versions, resolve_version
from heatstressbench.errors import RecordError


def _preset(reference: str) -> tuple[str, Path]:
    definition, path, _ = load("presets", reference)
    provider_id = manifest_provider(definition)
    data_provider(provider_id)
    return provider_id, path


def _month(value: str, option: str) -> tuple[int, int]:
    try:
        parsed = datetime.strptime(value, "%Y-%m")
    except ValueError as error:
        raise RecordError(f"{option} must use YYYY-MM") from error
    if parsed.strftime("%Y-%m") != value:
        raise RecordError(f"{option} must use YYYY-MM")
    return parsed.year, parsed.month


def data(args: argparse.Namespace) -> int:
    preset = args.preset
    provider_id, preset_path = _preset(preset)
    provider = data_provider(provider_id)
    if args.action == "acquire":
        if provider.acquire is None:
            raise RecordError(f"preset does not acquire remote data: {preset}")
        start_year, start_month = _month(args.from_month, "--from")
        end_year, end_month = _month(args.to_month, "--to")
        start = datetime(start_year, start_month, 1).date()
        end = datetime(
            end_year,
            end_month,
            calendar.monthrange(end_year, end_month)[1],
        ).date()
        if start > end:
            raise RecordError("--from must not be after --to")
        emit(provider.acquire(preset_path, Path(args.output), start, end))
        return 0

    bundle = Path(args.output if args.action == "build" else args.bundle)
    if args.action == "build":
        if provider_id != "generated" and args.rows is not None:
            raise RecordError("--rows is supported only for Generator N")
        result = provider.build(
            bundle,
            BuildInputs(
                preset_path,
                Path(args.source) if args.source else None,
                Path(args.mapping) if args.mapping else None,
                Path(args.source_notes) if args.source_notes else None,
                args.rows,
            ),
        )
    else:
        result = provider.verify(
            bundle,
            preset_path,
            Path(args.source) if args.source else None,
        )
    emit(result)
    return 0


def catalog(args: argparse.Namespace) -> int:
    result = (
        {"ids": ids(args.kind), "kind": args.kind}
        if args.action == "list"
        else describe(args.kind, args.reference)
    )
    emit(result)
    return 0


def public_catalog(args: argparse.Namespace) -> int:
    kind = "presets" if args.command == "datasets" else args.command
    records = []
    for reference in ids(kind):
        definition, _, digest = load(kind, reference)
        record = {"id": reference, "sha256": digest}
        if kind == "presets":
            record["provider"] = definition.get("provider")
            compatible = []
            for target_id in ids("targets"):
                for version in listed_versions(target_id):
                    resolved = resolve_version(target_id, version)
                    if any(claim["dataset"] == reference for claim in resolved.tested):
                        compatible.append({"target": target_id, "version": version})
            record["tested_targets"] = compatible
        elif kind == "targets":
            default = resolve_version(reference)
            record["display_name"] = definition.get("display_name", reference)
            record["default_version"] = default.requested
            record["catalogue_sha256"] = default.catalogue_sha256
            versions = []
            for version in listed_versions(reference):
                resolved = resolve_version(reference, version)
                versions.append(
                    {
                        "adapter_profile": resolved.adapter_profile,
                        "entry_sha256": resolved.entry_sha256,
                        "resolved": resolved.resolved,
                        "source": resolved.source,
                        "support": resolved.support,
                        "tested": resolved.tested,
                        "version": version,
                    }
                )
            record["versions"] = versions
        elif kind == "metrics":
            record["operations"] = definition.get("operations", [])
        records.append(record)
    result = {args.command: records}
    if args.json_output:
        emit(result)
    else:
        for record in records:
            suffix = (
                record.get("provider")
                or record.get("display_name")
                or ", ".join(str(value) for value in record.get("operations", []))
            )
            print(f"{record['id']}" + (f"\t{suffix}" if suffix else ""))
    return 0

"""Run lifecycle command handlers."""

from __future__ import annotations

import argparse
from pathlib import Path

from heatstressbench.app.commands.common import emit
from heatstressbench.app.run.service import analyze, execute, resume_run, status, verify_run
from heatstressbench.app.run.state import read_run_state


def analyze_run(args: argparse.Namespace) -> int:
    result = analyze(Path(args.run), overwrite=bool(args.overwrite))
    if args.json_output:
        emit(result)
    else:
        print(
            f"Pairwise analysis complete: {result['run']}/analysis/pairwise\n"
            f"Manifest: {result['manifest']}"
        )
    return 0


def run(args: argparse.Namespace) -> int:
    result = execute(
        Path(args.config),
        dataset_source=Path(args.dataset_source) if args.dataset_source else None,
    )
    manifest = result["manifest"]
    assert isinstance(manifest, dict)
    if args.json_output:
        emit(result)
        return 0
    root = result["run"]
    state = read_run_state(Path(str(root)))
    targets = manifest["execution"]["target_order"]
    analysis = state["analysis"]
    dataset = manifest.get("dataset")
    rows = dataset.get("accepted_rows") if isinstance(dataset, dict) else None
    analysis_label = (
        "Performance summary" if manifest.get("purpose") == "performance" else "Pairwise analysis"
    )
    print(
        f"Run succeeded: {root}\n"
        f"Targets: {len(targets)}/{len(targets)} succeeded\n"
        + (f"Rows: {rows}\n" if isinstance(rows, int) else "")
        + f"{analysis_label}: {analysis['status']}\n"
        f"Manifest: {root}/run-manifest.json\n"
        f"Results: {root}/results\n"
        f"Bundle: {root}/bundle-manifest.json"
    )
    for contribution in result.get("contributions", []):
        print(
            f"\n{contribution['target']} {contribution['version']} verified but is not catalogued.\n"
            f"Contribution candidate: {contribution['directory']}\n"
            f"Open an issue: {contribution['issue_url']}\n"
            f"Or propose the replacement catalogue: {contribution['pr_url']}"
        )
    return 0


def resume(args: argparse.Namespace) -> int:
    result = resume_run(
        Path(args.run),
        dataset_source=Path(args.dataset_source) if args.dataset_source else None,
    )
    if args.json_output:
        emit(result)
    else:
        label = (
            "Run already completed"
            if result.get("already_completed")
            else "Run resumed successfully"
        )
        print(f"{label}: {Path(args.run).resolve()}")
    return 0


def run_status(args: argparse.Namespace) -> int:
    result = status(Path(args.run))
    if args.json_output:
        emit(result)
        return 0
    units = result["units"]
    print(
        f"Run: {result['run']}\n"
        f"Phase: {result['phase']}\n"
        f"Units: {units['succeeded']} succeeded, {units['failed']} failed, "
        f"{units['running']} running, {units['pending']} pending / {units['planned']} planned\n"
        f"Dataset: {result['reproduction']['dataset']}\n"
        f"Runtime images: {result['reproduction']['runtime_images']}\n"
        f"Upstream sources: {result['reproduction']['upstream_sources']}"
    )
    for contribution in result.get("contributions", []):
        print(f"Contribution candidate: {contribution}")
    return 0


def verify(args: argparse.Namespace) -> int:
    result = verify_run(
        Path(args.run),
        dataset_source=Path(args.dataset_source) if args.dataset_source else None,
        workers=args.workers,
    )
    if args.json_output:
        emit(result)
    else:
        suffix = " and checkpointed" if result["persisted"] else " without changing state"
        print(f"Run verified{suffix}: {Path(args.run).resolve()}")
    return 0

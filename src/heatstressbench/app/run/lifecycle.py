"""Terminal run analysis, bundle creation, and recovery checkpoints."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app import provenance
from heatstressbench.app.analysis.pairwise import (
    analyze_run,
    default_analysis_output,
    write_pairwise_analysis,
)
from heatstressbench.app.run.manifests import load_run, write_bundle_manifest
from heatstressbench.app.run.state import read as read_state
from heatstressbench.app.run.state import set_phase
from heatstressbench.app.targets.contribution import write_candidates
from heatstressbench.framework.records import atomic_write, read_object


def finalize(root: Path, *, pairwise: bool) -> dict[str, object]:
    loaded = load_run(root, require_execution_succeeded=True, require_verification_succeeded=True)
    root = loaded.root
    manifest = loaded.manifest
    provenance.require_execution_source(
        manifest.get("heatstressbench"),
        root=root,
        resolver=provenance.resolve_source_identity,
    )
    if pairwise:
        set_phase(root, "analyzing", section="analysis", status="running")
        try:
            output = default_analysis_output(root)
            write_pairwise_analysis(analyze_run(root), output, overwrite=output.exists())
        except Exception as error:
            set_phase(
                root,
                "failed",
                section="analysis",
                status="failed",
                failure=str(error),
                terminal=True,
            )
            write_bundle_manifest(root, verification="succeeded")
            raise
        set_phase(root, "analyzing", section="analysis", status="succeeded")
    else:
        set_phase(root, "analyzing", section="analysis", status="skipped")
    contributions = write_candidates(root)
    bundle = write_bundle_manifest(root, verification="succeeded")
    state = set_phase(root, "succeeded", terminal=True)
    return {
        "bundle": bundle,
        "contributions": contributions,
        "manifest": load_run(root).manifest,
        "run": str(root.resolve()),
        "state": state,
    }


def write_failure_bundle(root: Path) -> None:
    if not (root / "run-manifest.json").is_file() or (root / "bundle-manifest.json").exists():
        return
    state = read_state(root)
    verification = state.get("verification")
    status = verification.get("status") if isinstance(verification, dict) else "pending"
    write_bundle_manifest(root, verification=str(status))


def archive_failure_bundle(root: Path) -> None:
    source = root / "bundle-manifest.json"
    if not source.is_file():
        return
    try:
        if read_object(source).get("verification") == "succeeded":
            return
    except Exception:
        pass
    diagnostics = root / "diagnostics"
    diagnostics.mkdir(exist_ok=True)
    ordinal = 1
    while (destination := diagnostics / f"failed-bundle-{ordinal:03d}.json").exists():
        ordinal += 1
    source.rename(destination)


def archive_recovery_state(root: Path) -> None:
    source = root / "state.json"
    diagnostics = root / "diagnostics"
    diagnostics.mkdir(exist_ok=True)
    ordinal = 1
    while (destination := diagnostics / f"recovery-state-{ordinal:03d}.json").exists():
        ordinal += 1
    atomic_write(destination, source.read_bytes())
    destination.chmod(0o444)

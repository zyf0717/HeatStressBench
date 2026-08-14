"""Terminal run analysis, bundle creation, and recovery checkpoints."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app import provenance
from heatstressbench.app.analysis.decomposition_reporting import (
    analyze_decomposition,
    default_decomposition_output,
    write_decomposition_analysis,
)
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


def _is_decomposition(run: dict[str, object]) -> bool:
    dataset = run.get("dataset")
    return (
        run.get("mode") == "comparison"
        and isinstance(dataset, dict)
        and dataset.get("schema_id") == "hsb-wbgt-decomposition-sweep-v2"
    )


def run_analyses(
    root: Path,
    run: dict[str, object],
    *,
    pairwise: bool,
    overwrite: bool,
) -> dict[str, object]:
    """Write every requested run-owned analysis from verified result artifacts."""

    result: dict[str, object] = {}
    if _is_decomposition(run):
        output = default_decomposition_output(root)
        result["decomposition"] = write_decomposition_analysis(
            analyze_decomposition(root),
            output,
            overwrite=overwrite or output.exists(),
        )
    if pairwise:
        output = default_analysis_output(root)
        result["pairwise"] = write_pairwise_analysis(
            analyze_run(root), output, overwrite=overwrite or output.exists()
        )
    return result


def finalize(root: Path, *, pairwise: bool) -> dict[str, object]:
    loaded = load_run(root, require_execution_succeeded=True, require_verification_succeeded=True)
    root = loaded.root
    manifest = loaded.manifest
    provenance.require_execution_source(
        manifest.get("heatstressbench"),
        root=root,
        resolver=provenance.resolve_source_identity,
    )
    analyses_required = pairwise or _is_decomposition(manifest)
    if analyses_required:
        set_phase(root, "analyzing", section="analysis", status="running")
        try:
            analyses = run_analyses(
                root,
                manifest,
                pairwise=pairwise,
                overwrite=False,
            )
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
        analyses = {}
        set_phase(root, "analyzing", section="analysis", status="skipped")
    contributions = write_candidates(root)
    bundle = write_bundle_manifest(root, verification="succeeded")
    state = set_phase(root, "succeeded", terminal=True)
    return {
        "bundle": bundle,
        "analyses": analyses,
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
        state = read_state(root)
        if (
            read_object(source).get("verification") == "succeeded"
            and state.get("phase") == "succeeded"
        ):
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


def archive_recovery_bundle(root: Path) -> None:
    """Retain a superseded terminal inventory before publishing recovered results."""

    source = root / "bundle-manifest.json"
    if not source.is_file():
        return
    diagnostics = root / "diagnostics"
    diagnostics.mkdir(exist_ok=True)
    ordinal = 1
    while (destination := diagnostics / f"recovery-bundle-{ordinal:03d}.json").exists():
        ordinal += 1
    source.rename(destination)

"""Non-destructive catalogue candidates from verified untested targets."""

from __future__ import annotations

import copy
from pathlib import Path
from urllib.parse import urlencode

import yaml

from heatstressbench.app.run.manifests import load_run
from heatstressbench.app.targets.versions import resolve_version
from heatstressbench.errors import RunError
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    sha256_bytes,
    sha256_file,
)

_REPOSITORY = "https://github.com/zyf0717/HeatStressBench"


def write_candidates(root: Path) -> list[dict[str, str]]:
    """Write complete proposed catalogues without touching packaged resources."""

    loaded = load_run(root, require_verification_succeeded=True)
    root = loaded.root
    manifest = loaded.manifest
    targets = manifest.get("targets")
    dataset = manifest.get("dataset")
    if not isinstance(targets, dict) or not isinstance(dataset, dict):
        raise RunError("run contribution identity is incomplete")
    results = []
    for target, record in targets.items():
        if not isinstance(target, str) or not isinstance(record, dict):
            raise RunError("run contribution target identity differs")
        version = record.get("version")
        if not isinstance(version, dict) or version.get("support") == "tested":
            continue
        requested = version.get("requested")
        artifact = version.get("source_artifact")
        if not isinstance(requested, str) or not requested:
            raise RunError(f"run contribution target version differs: {target}")
        resolved = resolve_version(target, requested)
        recorded_catalogue_digest = version.get("catalogue_sha256")
        if (
            not isinstance(recorded_catalogue_digest, str)
            or resolved.catalogue_sha256 != recorded_catalogue_digest
        ):
            raise RunError(f"target catalogue changed since resolution: {target}")
        try:
            catalogue = yaml.safe_load(resolved.catalogue_path.read_bytes())
        except (OSError, yaml.YAMLError) as error:
            raise RunError(f"target catalogue base is unreadable: {target}") from error
        if not isinstance(catalogue, dict) or not isinstance(catalogue.get("versions"), dict):
            raise RunError(f"target catalogue base differs: {target}")
        existing = catalogue["versions"].get(requested)
        entry: dict[str, object] = (
            copy.deepcopy(existing)
            if isinstance(existing, dict)
            else {
                "revision": {"version": requested},
                "adapter_profile": resolved.adapter_profile,
                "tested": {"datasets": [], "purposes": []},
            }
        )
        tested = entry.get("tested")
        if (
            not isinstance(tested, dict)
            or not isinstance(tested.get("datasets"), list)
            or not isinstance(tested.get("purposes"), list)
        ):
            raise RunError(f"target catalogue tested coverage differs: {target}")
        tested_dataset = dataset.get("preset") or dataset.get("provider")
        purpose = manifest.get("purpose")
        if not isinstance(tested_dataset, str) or purpose not in {
            "comparison",
            "decomposition",
            "performance",
        }:
            raise RunError(f"run contribution tested claim differs: {target}")
        if tested_dataset not in tested["datasets"]:
            tested["datasets"].append(tested_dataset)
        if purpose not in tested["purposes"]:
            tested["purposes"].append(purpose)
        if isinstance(artifact, dict) and isinstance(artifact.get("sha256"), str):
            acquisition = {"source_sha256": artifact["sha256"]}
            if isinstance(artifact.get("url"), str):
                acquisition["source_url"] = artifact["url"]
            entry["acquisition"] = acquisition
        catalogue["versions"][requested] = entry
        replacement_content = yaml.safe_dump(
            catalogue, sort_keys=False, allow_unicode=False
        ).encode("utf-8")
        evidence = {
            "adapter_build_sha256": record.get("adapter_build_sha256"),
            "dataset": {
                "accepted_rows": dataset.get("accepted_rows"),
                "preset": dataset.get("preset"),
                "provider": dataset.get("provider"),
            },
            "heatstressbench": manifest.get("heatstressbench"),
            "image": record.get("image"),
            "purpose": purpose,
            "run_manifest_sha256": sha256_file(root / "run-manifest.json"),
            "source_artifact": artifact,
            "target": target,
            "version": requested,
            "verification": "succeeded",
        }
        title = f"Tested target version: {target} {requested}"
        body = (
            f"HeatStressBench verified `{target}` `{requested}`.\n\n"
            f"- Dataset: `{dataset.get('preset') or dataset.get('provider')}`\n"
            f"- Purpose: `{purpose}`\n"
            f"- Rows: `{dataset.get('accepted_rows')}`\n"
            f"- Run manifest SHA-256: `{evidence['run_manifest_sha256']}`\n"
            f"- Replacement catalogue SHA-256: `{sha256_bytes(replacement_content)}`\n"
        )
        files = {
            "evidence.json": canonical_json(evidence),
            "issue.md": f"# {title}\n\n{body}".encode(),
            "versions.yaml": replacement_content,
        }
        destination = root / "contribution" / "targets" / target
        if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
            raise RunError(f"run contribution target is unsafe: {target}")
        destination.mkdir(parents=True, exist_ok=True)
        for name in files:
            (destination / f".{name}.tmp").unlink(missing_ok=True)
        existing = {path.name for path in destination.iterdir()}
        if not existing <= set(files):
            raise RunError(f"run contribution target differs: {target}")
        for name, content in files.items():
            path = destination / name
            if path.exists():
                path.chmod(0o644)
            try:
                atomic_write(path, content)
            finally:
                if path.exists():
                    path.chmod(0o444)
        issue_url = f"{_REPOSITORY}/issues/new?{urlencode({'title': title, 'body': body})}"
        edit_url = (
            f"{_REPOSITORY}/edit/main/src/heatstressbench/app/resources/targets/"
            f"{target}/versions.yaml"
        )
        for path in destination.iterdir():
            path.chmod(0o444)
        results.append(
            {
                "directory": str(destination),
                "issue_url": issue_url,
                "pr_url": edit_url,
                "target": target,
                "version": requested,
            }
        )
    return results

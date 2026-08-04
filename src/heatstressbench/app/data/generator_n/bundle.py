"""Generate and verify deterministic Generator N bundles."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.data.generator_n.generator import (
    RECIPE_ID,
    ROW_COUNT,
    SCHEMA_ID,
    SEED,
    generate_rows,
)
from heatstressbench.app.data.generator_n.serialization import (
    canonical_json_bytes,
    serialize_row_digests,
    serialize_workload,
    sha256_hex,
)
from heatstressbench.errors import BundleError

WORKLOAD_FILENAME = "workload.csv"
ROW_DIGEST_FILENAME = "row-digests.csv"
MANIFEST_FILENAME = "manifest.json"


@dataclass(frozen=True, slots=True)
class BundleSummary:
    output: Path
    row_count: int
    workload_bytes: int
    workload_sha256: str
    row_digests_sha256: str


def _write_exclusive(path: Path, content: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(content)


def _generated_content() -> tuple[bytes, bytes]:
    rows = generate_rows()
    return serialize_workload(rows), serialize_row_digests(rows)


def _summary(output: Path, workload: bytes, row_digests: bytes) -> BundleSummary:
    return BundleSummary(
        output,
        ROW_COUNT,
        len(workload),
        sha256_hex(workload),
        sha256_hex(row_digests),
    )


def generate_bundle(output: Path) -> BundleSummary:
    """Write one deterministic bundle to a new directory."""

    if output.exists():
        raise BundleError(f"output already exists: {output}")
    workload, row_digests = _generated_content()
    manifest = {
        "artifacts": {
            WORKLOAD_FILENAME: sha256_hex(workload),
            ROW_DIGEST_FILENAME: sha256_hex(row_digests),
        },
        "recipe": {"id": RECIPE_ID, "rows": ROW_COUNT, "seed": f"0x{SEED:016x}"},
        "schema": SCHEMA_ID,
    }
    output.mkdir(parents=True)
    (output / WORKLOAD_FILENAME).write_bytes(workload)
    (output / ROW_DIGEST_FILENAME).write_bytes(row_digests)
    (output / MANIFEST_FILENAME).write_bytes(canonical_json_bytes(manifest))
    return _summary(output, workload, row_digests)


def verify_bundle(bundle: Path) -> BundleSummary:
    """Verify a Generator N bundle against the deterministic implementation."""

    try:
        workload = (bundle / WORKLOAD_FILENAME).read_bytes()
        row_digests = (bundle / ROW_DIGEST_FILENAME).read_bytes()
        manifest = json.loads((bundle / MANIFEST_FILENAME).read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"bundle is incomplete: {bundle}") from error

    expected_workload, expected_digests = _generated_content()
    if workload != expected_workload or row_digests != expected_digests:
        raise BundleError("bundle does not reproduce Generator N")

    expected = {
        WORKLOAD_FILENAME: sha256_hex(workload),
        ROW_DIGEST_FILENAME: sha256_hex(row_digests),
    }
    if manifest.get("artifacts") != expected:
        raise BundleError("bundle manifest digest differs")
    if manifest.get("recipe", {}).get("id") != RECIPE_ID or manifest.get("schema") != SCHEMA_ID:
        raise BundleError("bundle recipe or schema differs")
    return _summary(bundle, workload, row_digests)

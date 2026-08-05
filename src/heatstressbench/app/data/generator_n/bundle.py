"""Generate and verify deterministic Generator N bundles."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from heatstressbench.app.data.generator_n.generator import (
    RECIPE_ID,
    ROW_COUNT,
    SCALABLE_RECIPE_ID,
    SCHEMA_ID,
    SEED,
    iter_records,
)
from heatstressbench.app.data.generator_n.serialization import (
    ROW_DIGEST_HEADER,
    WORKLOAD_HEADER,
    canonical_json_bytes,
    canonical_row_line,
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


def _summary(
    output: Path,
    row_count: int,
    workload_bytes: int,
    workload_sha256: str,
    row_digests_sha256: str,
) -> BundleSummary:
    return BundleSummary(
        output,
        row_count,
        workload_bytes,
        workload_sha256,
        row_digests_sha256,
    )


def generate_bundle(output: Path, row_count: int = ROW_COUNT) -> BundleSummary:
    """Write one deterministic bundle to a new directory."""

    if output.exists():
        raise BundleError(f"output already exists: {output}")
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 1:
        raise BundleError("Generator N row count must be a positive integer")
    recipe_id = RECIPE_ID if row_count == ROW_COUNT else SCALABLE_RECIPE_ID
    workload_hash = sha256()
    row_digests_hash = sha256()
    workload_bytes = 0

    output.mkdir(parents=True)
    with (
        (output / WORKLOAD_FILENAME).open("xb") as workload_stream,
        (output / ROW_DIGEST_FILENAME).open("xb") as digest_stream,
    ):
        workload_stream.write(WORKLOAD_HEADER)
        digest_stream.write(ROW_DIGEST_HEADER)
        workload_hash.update(WORKLOAD_HEADER)
        row_digests_hash.update(ROW_DIGEST_HEADER)
        workload_bytes += len(WORKLOAD_HEADER)
        for record in iter_records(row_count):
            line = canonical_row_line(record.row)
            digest_line = f"{record.row.row_id},{sha256_hex(line)}\n".encode("ascii")
            workload_stream.write(line)
            digest_stream.write(digest_line)
            workload_hash.update(line)
            row_digests_hash.update(digest_line)
            workload_bytes += len(line)

    workload_digest = workload_hash.hexdigest()
    row_digests_digest = row_digests_hash.hexdigest()
    manifest = {
        "artifacts": {
            WORKLOAD_FILENAME: workload_digest,
            ROW_DIGEST_FILENAME: row_digests_digest,
        },
        "recipe": {"id": recipe_id, "rows": row_count, "seed": f"0x{SEED:016x}"},
        "schema": SCHEMA_ID,
    }
    (output / MANIFEST_FILENAME).write_bytes(canonical_json_bytes(manifest))
    return _summary(output, row_count, workload_bytes, workload_digest, row_digests_digest)


def verify_bundle(bundle: Path) -> BundleSummary:
    """Verify a Generator N bundle against the deterministic implementation."""

    try:
        manifest = json.loads((bundle / MANIFEST_FILENAME).read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"bundle is incomplete: {bundle}") from error

    recipe = manifest.get("recipe")
    if not isinstance(recipe, dict):
        raise BundleError("bundle recipe is invalid")
    recipe_id = recipe.get("id")
    row_count = recipe.get("rows")
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 1:
        raise BundleError("bundle recipe row count is invalid")
    expected_recipe_id = RECIPE_ID if row_count == ROW_COUNT else SCALABLE_RECIPE_ID
    if (
        recipe_id != expected_recipe_id
        or recipe.get("seed") != f"0x{SEED:016x}"
        or manifest.get("schema") != SCHEMA_ID
    ):
        raise BundleError("bundle recipe or schema differs")

    workload_hash = sha256()
    row_digests_hash = sha256()
    workload_bytes = 0
    try:
        with (
            (bundle / WORKLOAD_FILENAME).open("rb") as workload_stream,
            (bundle / ROW_DIGEST_FILENAME).open("rb") as digest_stream,
        ):
            workload_header = workload_stream.readline()
            digest_header = digest_stream.readline()
            if workload_header != WORKLOAD_HEADER or digest_header != ROW_DIGEST_HEADER:
                raise BundleError("bundle does not reproduce Generator N")
            workload_hash.update(workload_header)
            row_digests_hash.update(digest_header)
            workload_bytes += len(workload_header)
            for record in iter_records(row_count):
                expected_line = canonical_row_line(record.row)
                expected_digest_line = f"{record.row.row_id},{sha256_hex(expected_line)}\n".encode(
                    "ascii"
                )
                if (
                    workload_stream.readline() != expected_line
                    or digest_stream.readline() != expected_digest_line
                ):
                    raise BundleError("bundle does not reproduce Generator N")
                workload_hash.update(expected_line)
                row_digests_hash.update(expected_digest_line)
                workload_bytes += len(expected_line)
            if workload_stream.read(1) or digest_stream.read(1):
                raise BundleError("bundle does not reproduce Generator N")
    except OSError as error:
        raise BundleError(f"bundle is incomplete: {bundle}") from error

    workload_digest = workload_hash.hexdigest()
    row_digests_digest = row_digests_hash.hexdigest()
    expected = {
        WORKLOAD_FILENAME: workload_digest,
        ROW_DIGEST_FILENAME: row_digests_digest,
    }
    if manifest.get("artifacts") != expected:
        raise BundleError("bundle manifest digest differs")
    return _summary(bundle, row_count, workload_bytes, workload_digest, row_digests_digest)

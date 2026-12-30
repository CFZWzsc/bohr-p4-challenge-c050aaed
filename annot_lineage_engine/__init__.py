"""Clean-room literature annotation harvesting, lineage DAG, and contract verification engine."""
from __future__ import annotations

SCHEMA_REVISION = "2026.12.r2"
RESULT_BYTE_CEILING = 19_000
STDOUT_BYTE_CEILING = 2_000
MAX_SCAN_FILES = 400
MAX_DIR_DEPTH = 24
TEXT_READ_CAP_BYTES = 4 * 1024 * 1024
BINARY_INSPECT_CAP_BYTES = 32 * 1024 * 1024

__all__ = [
    "SCHEMA_REVISION",
    "RESULT_BYTE_CEILING",
    "STDOUT_BYTE_CEILING",
    "MAX_SCAN_FILES",
    "MAX_DIR_DEPTH",
    "TEXT_READ_CAP_BYTES",
    "BINARY_INSPECT_CAP_BYTES",
]

"""Verify an uploaded quality artifact against its trusted SHA-256 digest."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


def verify_artifact_digest(artifact_bytes: bytes, expected_digest: str) -> str:
    if not isinstance(artifact_bytes, bytes) or not artifact_bytes:
        raise ValueError("artifact archive must be non-empty bytes")
    if not isinstance(expected_digest, str) or not _SHA256.fullmatch(expected_digest):
        raise ValueError("expected artifact digest must be sha256 followed by 64 lowercase hex characters")
    actual_digest = "sha256:" + hashlib.sha256(artifact_bytes).hexdigest()
    if actual_digest != expected_digest:
        raise ValueError("downloaded artifact digest does not match trusted upload metadata")
    return actual_digest


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: quality_artifact_integrity.py ARTIFACT_ARCHIVE EXPECTED_SHA256", file=sys.stderr)
        return 2
    try:
        archive = Path(args[0]).read_bytes()
        verified = verify_artifact_digest(archive, args[1])
    except (OSError, ValueError) as exc:
        print(f"QUALITY ARTIFACT INTEGRITY FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"QUALITY_ARTIFACT_DIGEST_VERIFIED={verified}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

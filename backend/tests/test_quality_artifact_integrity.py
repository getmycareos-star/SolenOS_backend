from __future__ import annotations

import hashlib
import pytest

from scripts.quality_artifact_integrity import verify_artifact_digest


def test_uploaded_artifact_digest_accepts_exact_archive_bytes():
    archive = b"quality evidence archive bytes"
    expected = "sha256:" + hashlib.sha256(archive).hexdigest()
    assert verify_artifact_digest(archive, expected) == expected


def test_tampered_uploaded_artifact_is_rejected():
    uploaded_archive = b"original quality evidence archive"
    trusted_digest = "sha256:" + hashlib.sha256(uploaded_archive).hexdigest()
    tampered_archive = b"modified quality evidence archive"
    with pytest.raises(ValueError, match="does not match trusted upload metadata"):
        verify_artifact_digest(tampered_archive, trusted_digest)


def test_malformed_or_empty_artifact_digest_is_rejected():
    with pytest.raises(ValueError, match="non-empty bytes"):
        verify_artifact_digest(b"", "sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="sha256"):
        verify_artifact_digest(b"evidence", "not-a-digest")

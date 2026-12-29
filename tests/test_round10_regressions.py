from __future__ import annotations

import hashlib
import os
import plistlib
import stat
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from iphone_backup.verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
)


def _cache_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    backup = tmp_path / "cache"
    backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest")
    for name in ("Manifest.plist", "Info.plist", "Status.plist"):
        (backup / name).write_bytes(plistlib.dumps({"fixture": name}))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    calls = {"audit": 0}

    @contextmanager
    def open_candidate(*_args, **_kwargs):
        yield object()

    def audit(*_args):
        calls["audit"] += 1
        return 1, 7, "ok", {}

    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)
    return verifier, backup, calls


def test_audit_cache_invalidates_unexpected_root_entry(tmp_path, monkeypatch):
    verifier, backup, calls = _cache_fixture(tmp_path, monkeypatch)
    verifier.verify_candidate(backup)
    (backup / "unexpected-root-entry").write_text("new inventory")
    verifier.verify_candidate(backup)
    assert calls["audit"] == 2


@pytest.mark.parametrize("metadata", ["Manifest.plist", "Info.plist", "Status.plist"])
def test_audit_cache_invalidates_each_metadata_plist(tmp_path, monkeypatch, metadata):
    verifier, backup, calls = _cache_fixture(tmp_path, monkeypatch)
    verifier.verify_candidate(backup)
    path = backup / metadata
    path.write_bytes(path.read_bytes() + b" ")
    verifier.verify_candidate(backup)
    assert calls["audit"] == 2


def test_payload_audit_rejects_symlinked_hash_directory(tmp_path):
    root = tmp_path / "backup"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    file_id = "ab" + "1" * 38
    (outside / file_id).write_bytes(b"payload")
    (root / "ab").symlink_to(outside, target_is_directory=True)
    entry = SimpleNamespace(file_id=file_id, size=7, mode=stat.S_IFREG | 0o600, encryption_key=b"")
    with pytest.raises(VerificationError, match="payload is missing or unreadable"):
        EncryptedBackupVerifier._read_payload_file(
            root / "ab" / file_id, SimpleNamespace(is_encrypted=False), entry, root.stat().st_dev
        )


def test_candidate_audit_normalizes_unexpected_exception(tmp_path, monkeypatch):
    verifier, backup, _calls = _cache_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(
        verifier, "_audit_payload",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("adapter exploded")),
    )
    with pytest.raises(VerificationError, match="encrypted manifest payload audit failed"):
        verifier.verify_candidate(backup)


def test_payload_path_rejects_invalid_manifest_identifier(tmp_path):
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    with pytest.raises(VerificationError, match="invalid or unresolved file identifier"):
        verifier._payload_path(tmp_path, SimpleNamespace(file_id="../escape"))

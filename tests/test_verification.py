import plistlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from iphone_backup.models import VerificationLevel
from iphone_backup.verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
)


def make_backup(path: Path, *, encrypted: bool = True) -> Path:
    path.mkdir()
    (path / "Status.plist").write_bytes(plistlib.dumps({"State": "Complete"}))
    (path / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": "device-1",
        "Target Identifier": "device-1",
    }))
    (path / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": encrypted}))
    (path / "Manifest.db").write_bytes(b"encrypted database placeholder")
    return path


def test_verifier_decrypts_manifest_and_returns_limited_assurance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = make_backup(tmp_path / "backup")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout="test-secret\n")

    class FakeBackup:
        target_identifier = "device-1"

        @classmethod
        def from_path(cls, path, password):
            assert path == backup_path
            assert password == "test-secret"
            return cls()

        def iter_files(self):
            return iter((object(), object(), object()))

    monkeypatch.setattr("iphone_backup.verification.subprocess.run", fake_run)
    monkeypatch.setitem(sys.modules, "pyiosbackup", SimpleNamespace(Backup=FakeBackup))
    verifier = EncryptedBackupVerifier(VerificationConfig(
        device_udid="device-1",
        secret_tool="/usr/bin/secret-tool",
    ))

    evidence = verifier.verify(backup_path)
    assert evidence.level is VerificationLevel.ENCRYPTED_MANIFEST
    assert evidence.manifest_ok is True
    assert evidence.file_count == 3
    assert "payload contents not fully audited" in evidence.details
    command, kwargs = calls[0]
    assert command == [
        "/usr/bin/secret-tool", "lookup", "service", "iphone-backup", "device", "device-1"
    ]
    assert kwargs["capture_output"] is True
    assert "test-secret" not in command


def test_verifier_rejects_unencrypted_backup_before_keyring_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = make_backup(tmp_path / "backup", encrypted=False)
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: pytest.fail("keyring should not be queried"),
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="does not declare encryption"):
        verifier.verify(backup_path)


def test_verifier_rejects_empty_keyring_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="\n"),
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    with pytest.raises(VerificationError, match="empty backup password"):
        verifier.verify(backup_path)


def test_verifier_rejects_missing_metadata(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup"
    backup_path.mkdir()
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="missing required files"):
        verifier.verify(backup_path)


def test_verifier_rejects_wrong_device_identity(tmp_path: Path) -> None:
    backup_path = make_backup(tmp_path / "backup")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="differs from verifier configuration"):
        verifier.verify(backup_path, device_udid="device-2")


def test_verifier_rejects_symlinked_manifest_metadata(tmp_path: Path) -> None:
    backup_path = make_backup(tmp_path / "backup")
    target = tmp_path / "outside.plist"
    target.write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (backup_path / "Manifest.plist").unlink()
    (backup_path / "Manifest.plist").symlink_to(target)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="not a regular file"):
        verifier.verify(backup_path)


def test_verifier_rejects_backup_from_different_iphone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = make_backup(tmp_path / "backup")
    (backup_path / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": "other-device",
        "Target Identifier": "other-device",
    }))
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: pytest.fail("wrong-device backup must fail before keyring lookup"),
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(
        device_udid="device-1",
        secret_tool="/usr/bin/secret-tool",
    ))
    with pytest.raises(VerificationError, match="does not identify the expected iPhone"):
        verifier.verify(backup_path)

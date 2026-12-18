import plistlib
import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.version import Version

from iphone_backup.models import VerificationLevel
from iphone_backup.verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
)


def make_backup(path: Path, *, encrypted: bool = True) -> Path:
    path.mkdir()
    (path / "Status.plist").write_bytes(plistlib.dumps({"State": "Complete", "SnapshotState": "finished"}))
    (path / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": "device-1",
        "Target Identifier": "device-1",
    }))
    (path / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": encrypted}))
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Files (fileID TEXT)")
    (path / "Manifest.db").write_bytes(connection.serialize())
    connection.close()
    return path


def install_pyiosbackup(monkeypatch: pytest.MonkeyPatch, *, file_count: int = 3):
    package = types.ModuleType("pyiosbackup")
    package.__path__ = []
    backup_module = types.ModuleType("pyiosbackup.backup")
    keybag_module = types.ModuleType("pyiosbackup.keybag")
    manifest_plist_module = types.ModuleType("pyiosbackup.manifest_plist")
    manifest_dbs_package = types.ModuleType("pyiosbackup.manifest_dbs")
    manifest_dbs_package.__path__ = []
    sqlite_module = types.ModuleType("pyiosbackup.manifest_dbs.sqlite3")
    mbdb_module = types.ModuleType("pyiosbackup.manifest_dbs.mbdb")
    connections = []

    class FakeManifestPlist:
        def __init__(self, data):
            self.data = data
            self.is_encrypted = data["IsEncrypted"]
            self.product_version = Version("17.0")
            self.manifest_key = b"manifest-key"

        @classmethod
        def from_path(cls, path):
            return cls(plistlib.loads(Path(path).read_bytes()))

    class FakeKeybag:
        @staticmethod
        def from_manifest(manifest, password):
            assert password == "test-secret"
            return FakeKeybag()

        def decrypt(self, data, key):
            assert key == b"manifest-key"
            return data

    class FakeManifestDbSqlite3:
        pass

    class FakeManifestDbMbdb:
        @classmethod
        def from_path(cls, path, manifest, keybag):
            raise AssertionError("modern test backup should use SQLite")

    class FakeBackup:
        def __init__(self, path, manifest_db, manifest, status, info, keybag):
            self.path = path
            self._manifest_db = manifest_db
            self.target_identifier = info["Target Identifier"]

        def iter_files(self):
            return iter([object() for _ in range(file_count)])

    backup_module.Backup = FakeBackup
    keybag_module.Keybag = FakeKeybag
    manifest_plist_module.ManifestPlist = FakeManifestPlist
    sqlite_module.ManifestDbSqlite3 = FakeManifestDbSqlite3
    mbdb_module.ManifestDbMbdb = FakeManifestDbMbdb
    package.backup = backup_module
    package.keybag = keybag_module
    package.manifest_plist = manifest_plist_module
    package.manifest_dbs = manifest_dbs_package
    manifest_dbs_package.sqlite3 = sqlite_module
    manifest_dbs_package.mbdb = mbdb_module

    for name, module in (
        ("pyiosbackup", package),
        ("pyiosbackup.backup", backup_module),
        ("pyiosbackup.keybag", keybag_module),
        ("pyiosbackup.manifest_plist", manifest_plist_module),
        ("pyiosbackup.manifest_dbs", manifest_dbs_package),
        ("pyiosbackup.manifest_dbs.sqlite3", sqlite_module),
        ("pyiosbackup.manifest_dbs.mbdb", mbdb_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    real_connect = sqlite3.connect

    def capture_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr("iphone_backup.verification.sqlite3.connect", capture_connect)
    return connections


def test_verifier_uses_in_memory_manifest_and_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    connections = install_pyiosbackup(monkeypatch)
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout="test-secret\n")

    monkeypatch.setattr("iphone_backup.verification.subprocess.run", fake_run)
    verifier = EncryptedBackupVerifier(VerificationConfig(
        device_udid="device-1",
        secret_tool="/usr/bin/secret-tool",
    ))

    evidence = verifier.verify(backup_path)
    assert evidence.level is VerificationLevel.ENCRYPTED_MANIFEST
    assert evidence.manifest_ok is True
    assert evidence.file_count == 3
    assert "payload contents not fully audited" in evidence.details
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")
    command, kwargs = calls[0]
    assert command == [
        "/usr/bin/secret-tool", "lookup", "service", "iphone-backup", "device", "device-1"
    ]
    assert kwargs["capture_output"] is True
    assert "test-secret" not in command


def test_verifier_closes_in_memory_manifest_when_iteration_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = make_backup(tmp_path / "backup")
    connections = install_pyiosbackup(monkeypatch)

    class BrokenBackup:
        def __init__(self, path, manifest_db, manifest, status, info, keybag):
            self.target_identifier = info["Target Identifier"]
        def iter_files(self):
            raise RuntimeError("iteration failed")

    monkeypatch.setattr(sys.modules["pyiosbackup.backup"], "Backup", BrokenBackup)
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="test-secret\n"),
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(
        device_udid="device-1", secret_tool="/usr/bin/secret-tool"
    ))

    with pytest.raises(VerificationError, match="could not be iterated"):
        verifier.verify(backup_path)
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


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


def test_manifest_sqlite_temp_store_is_memory_only() -> None:
    connection = EncryptedBackupVerifier._new_manifest_connection()
    try:
        assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        connection.close()


@pytest.mark.parametrize("status", [{"State": "Complete"}, {"SnapshotState": "in_progress"}])
def test_verifier_rejects_missing_or_unfinished_snapshot_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: dict
) -> None:
    backup_path = make_backup(tmp_path / "backup")
    (backup_path / "Status.plist").write_bytes(plistlib.dumps(status))
    verifier = EncryptedBackupVerifier(VerificationConfig(
        device_udid="device-1", secret_tool="/usr/bin/secret-tool"
    ))

    with pytest.raises(VerificationError, match="not marked finished"):
        verifier.verify(backup_path)

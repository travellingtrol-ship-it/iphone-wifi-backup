import plistlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from bpylist2 import archiver
from pyiosbackup.keybag import Keybag

from iphone_backup.models import VerificationLevel
from iphone_backup.verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
)


def make_backup(path: Path, *, encrypted: bool = True, file_count: int = 3) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "Status.plist").write_bytes(plistlib.dumps({
        "SnapshotState": "finished",
        "Date": datetime.now(timezone.utc),
        "Version": "3.2",
        "BackupState": "new",
        "IsFullBackup": False,
        "UUID": "device-1",
    }))
    (path / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": "device-1",
        "Target Identifier": "device-1",
    }))
    (path / "Manifest.plist").write_bytes(plistlib.dumps({
        "IsEncrypted": encrypted,
        "BackupKeyBag": b"test-keybag",
        "ManifestKey": b"manifest-key",
        "Lockdown": {"ProductVersion": "17.0"},
    }))
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)"
    )
    for index in range(1, file_count + 1):
        file_id = f"{index:040x}"
        connection.execute(
            "INSERT INTO Files VALUES (?, ?, ?, ?, ?)",
            (file_id, "RootDomain", f"file-{index}.dat", 1, str(index).encode("ascii")),
        )
        payload = path / file_id[:2] / file_id
        payload.parent.mkdir(exist_ok=True)
        payload.write_bytes(bytes(32))
    (path / "Manifest.db").write_bytes(connection.serialize())
    connection.close()
    return path


def install_pyiosbackup(monkeypatch: pytest.MonkeyPatch):
    connections = []

    class FakeArchive:
        def __init__(self, index: int):
            self.object = {
                "LastModified": 1,
                "LastStatusChange": 1,
                "Birth": 1,
                "Size": 16,
                "Mode": 0o100644,
                "GroupID": 20,
                "UserID": 501,
                "EncryptionKey": b"encrypted-file-key",
            }
            self.index = index

        def decode(self, key: str):
            if key == "RelativePath":
                return f"file-{self.index}.dat"
            if key == "EncryptionKey":
                return SimpleNamespace(NSdata=b"encrypted-file-key")
            raise KeyError(key)

    def fake_unarchive(data: bytes):
        return FakeArchive(int(data.decode("ascii")))

    class FakeKeybag:
        @staticmethod
        def from_manifest(manifest, password):
            assert password == "test-secret"
            return FakeKeybag()

        def decrypt(self, data, key):
            assert key == b"manifest-key"
            return data

    monkeypatch.setattr(archiver, "unarchive", fake_unarchive)
    monkeypatch.setattr(Keybag, "from_manifest", staticmethod(FakeKeybag.from_manifest))

    real_connect = sqlite3.connect

    def capture_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr("iphone_backup.verification.sqlite3.connect", capture_connect)
    return connections


def install_password_lookup(monkeypatch: pytest.MonkeyPatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout="test-secret\n")

    monkeypatch.setattr("iphone_backup.verification.subprocess.run", fake_run)
    return calls


def verifier() -> EncryptedBackupVerifier:
    return EncryptedBackupVerifier(VerificationConfig(
        device_udid="device-1",
        secret_tool="/usr/bin/secret-tool",
    ))


def test_verifier_uses_in_memory_manifest_and_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    connections = install_pyiosbackup(monkeypatch)
    calls = install_password_lookup(monkeypatch)

    evidence = verifier().verify(backup_path)

    assert evidence.level is VerificationLevel.PAYLOAD_AUDIT
    assert evidence.manifest_ok is True
    assert evidence.file_count == 3
    assert "every manifest-listed regular payload exists" in evidence.details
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
    install_password_lookup(monkeypatch)
    monkeypatch.setattr(
        archiver,
        "unarchive",
        lambda data: (_ for _ in ()).throw(RuntimeError("iteration failed")),
    )

    with pytest.raises(VerificationError, match="manifest or payload audit failed"):
        verifier().verify(backup_path)
    assert len(connections) == 1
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
    with pytest.raises(VerificationError, match="does not declare encryption"):
        verifier().verify(backup_path)


def test_verifier_rejects_empty_keyring_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="\n"),
    )
    with pytest.raises(VerificationError, match="empty backup password"):
        verifier().verify(backup_path)


def test_verifier_rejects_missing_metadata(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup"
    backup_path.mkdir()
    with pytest.raises(VerificationError, match="missing required files"):
        verifier().verify(backup_path)


def test_verifier_rejects_wrong_device_identity(tmp_path: Path) -> None:
    backup_path = make_backup(tmp_path / "backup")
    with pytest.raises(VerificationError, match="differs from verifier configuration"):
        verifier().verify(backup_path, device_udid="device-2")


def test_verifier_rejects_symlinked_manifest_metadata(tmp_path: Path) -> None:
    backup_path = make_backup(tmp_path / "backup")
    target = tmp_path / "outside.plist"
    target.write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (backup_path / "Manifest.plist").unlink()
    (backup_path / "Manifest.plist").symlink_to(target)
    with pytest.raises(VerificationError, match="not a regular file"):
        verifier().verify(backup_path)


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
    with pytest.raises(VerificationError, match="does not identify the expected iPhone"):
        verifier().verify(backup_path)


def test_manifest_sqlite_temp_store_is_memory_only() -> None:
    connection = EncryptedBackupVerifier._new_manifest_connection()
    try:
        assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        connection.close()


def test_verifier_rejects_unfinished_status_plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    status = plistlib.loads((backup_path / "Status.plist").read_bytes())
    status["SnapshotState"] = "inProgress"
    (backup_path / "Status.plist").write_bytes(plistlib.dumps(status))
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: pytest.fail("unfinished status must fail before keyring lookup"),
    )
    with pytest.raises(VerificationError, match="finished backup snapshot"):
        verifier().verify(backup_path)


def test_verifier_rejects_missing_manifest_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    install_pyiosbackup(monkeypatch)
    install_password_lookup(monkeypatch)
    (backup_path / "00" / f"{1:040x}").unlink()
    with pytest.raises(VerificationError, match="payload file is missing"):
        verifier().verify(backup_path)


def test_verifier_rejects_manifest_payload_size_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "backup")
    install_pyiosbackup(monkeypatch)
    install_password_lookup(monkeypatch)
    (backup_path / "00" / f"{1:040x}").write_bytes(b"too-small")
    with pytest.raises(VerificationError, match="payload size mismatch"):
        verifier().verify(backup_path)


def test_verifier_refuses_generation_with_in_progress_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = make_backup(tmp_path / "slot" / "device-1")
    marker = backup_path.parent / ".iphone-backup-in-progress.json"
    marker.write_text('{"transaction_id":"test"}', encoding="utf-8")
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: pytest.fail("in-progress marker must be checked before keyring lookup"),
    )
    with pytest.raises(VerificationError, match="marked as being updated"):
        verifier().verify(backup_path)


def test_verifier_can_audit_target_for_transaction_recovery_when_explicitly_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = make_backup(tmp_path / "slot" / "device-1")
    (backup_path.parent / ".iphone-backup-in-progress.json").write_text(
        '{"transaction_id":"test"}', encoding="utf-8"
    )
    install_pyiosbackup(monkeypatch)
    install_password_lookup(monkeypatch)
    evidence = verifier().verify(backup_path, allow_in_progress=True)
    assert evidence.level is VerificationLevel.PAYLOAD_AUDIT



def test_verify_with_inventory_reuses_one_open_manifest_and_keeps_audit_supplemental(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig

    backup_path = tmp_path / "backup"
    backup_path.mkdir()
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    fake_backup = SimpleNamespace(
        iter_files=lambda: iter([
            SimpleNamespace(hash_path="payload.bin", size=16, encryption_key=b"encrypted")
        ])
    )
    opened = []

    @contextmanager
    def open_once(path, device_udid=None, *, allow_in_progress=False):
        opened.append(fake_backup)
        yield fake_backup

    monkeypatch.setattr(verifier, "open_backup", open_once)
    monkeypatch.setattr(verifier, "_payload_size", lambda root_fd, relative_path: 32)

    evidence, inventory, error = verifier.verify_with_inventory(
        backup_path,
        inventory_callback=lambda backup: {"HomeDomain/Library/Preferences/test.plist": "a" * 64},
    )

    assert evidence.level is VerificationLevel.PAYLOAD_AUDIT
    assert evidence.file_count == 1
    assert inventory == {"HomeDomain/Library/Preferences/test.plist": "a" * 64}
    assert error is None
    assert len(opened) == 1
    assert opened[0] is fake_backup

    evidence, inventory, error = verifier.verify_with_inventory(
        backup_path,
        inventory_callback=lambda backup: (_ for _ in ()).throw(RuntimeError("audit failure")),
    )
    assert evidence.level is VerificationLevel.PAYLOAD_AUDIT
    assert inventory is None
    assert isinstance(error, RuntimeError)
    assert len(opened) == 2



def test_verifier_rejects_status_plist_without_device_uuid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = make_backup(tmp_path / "backup")
    status = plistlib.loads((backup_path / "Status.plist").read_bytes())
    status.pop("UUID")
    (backup_path / "Status.plist").write_bytes(plistlib.dumps(status))
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: pytest.fail("missing Status.plist UUID must fail before keyring lookup"),
    )
    with pytest.raises(VerificationError, match="Status.plist UUID is missing"):
        verifier().verify(backup_path)

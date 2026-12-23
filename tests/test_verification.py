from __future__ import annotations

import hashlib
import json
import os
import plistlib
import sqlite3
import stat
import sys
import types
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace

from packaging.version import Version

import pytest

from iphone_backup.models import ModelError, VerificationEvidence, VerificationLevel
from iphone_backup.verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
    has_payload_audit_evidence,
)


def _write_plist(path: Path, data: dict) -> None:
    with path.open("wb") as stream:
        plistlib.dump(data, stream)


def _write_completion_marker(
    backup_dir: Path,
    *,
    writer_exit: int = 0,
    udid: str = "00008110-001234567890001E",
    manifest_sha256: str | None = None,
) -> None:
    if manifest_sha256 is None:
        manifest_sha256 = hashlib.sha256(
            (backup_dir / "Manifest.db").read_bytes()
        ).hexdigest()
    payload = {
        "schema": 1,
        "writer_exit": writer_exit,
        "backup_udid": udid,
        "finished_at": "2026-12-18T00:00:00+00:00",
        "manifest_sha256": manifest_sha256,
    }
    (backup_dir / ".backup-complete.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )

def _make_fake_backup(tmp_path: Path, *, snapshot_state: str | None = "finished") -> Path:
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    _write_plist(
        backup_dir / "Manifest.plist",
        {
            "IsEncrypted": True,
            "Version": "10.0",
            "SystemDomainsVersion": "26.0",
            "WasPasscodeSet": True,
            "BackupKeyBag": b"",
        },
    )
    _write_plist(
        backup_dir / "Info.plist",
        {
            "Unique Identifier": "00008110-001234567890001E",
            "Target Identifier": "00008110-001234567890001E",
            "Device Name": "Test iPhone",
        },
    )
    status_data = {"State": "Complete", "IsFullBackup": True}
    if snapshot_state is not None:
        status_data["SnapshotState"] = snapshot_state
    _write_plist(backup_dir / "Status.plist", status_data)

    # Minimal valid SQLite manifest so file checks pass
    conn = sqlite3.connect(backup_dir / "Manifest.db")
    conn.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    _write_completion_marker(backup_dir)
    return backup_dir


def test_verify_rejects_missing_snapshot_state(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path, snapshot_state=None)
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="not marked finished"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_unfinished_snapshot_state(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path, snapshot_state="in_progress")
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="not marked finished"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_missing_completion_marker(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    (backup_dir / ".backup-complete.json").unlink()
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="no completion receipt"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_failed_writer_exit(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    _write_completion_marker(backup_dir, writer_exit=1)
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="did not exit cleanly"):
        with verifier.open_backup(backup_dir):
            pass

def test_verify_rejects_boolean_writer_exit(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    payload = json.loads((backup_dir / ".backup-complete.json").read_text())
    payload["writer_exit"] = False
    (backup_dir / ".backup-complete.json").write_text(json.dumps(payload))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="did not exit cleanly"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_missing_schema(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    payload = json.loads((backup_dir / ".backup-complete.json").read_text())
    payload.pop("schema")
    (backup_dir / ".backup-complete.json").write_text(json.dumps(payload))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="schema"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_naive_timestamp(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    payload = json.loads((backup_dir / ".backup-complete.json").read_text())
    payload["finished_at"] = "2026-12-18T00:00:00"
    (backup_dir / ".backup-complete.json").write_text(json.dumps(payload))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="timezone-aware"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_digest_mismatch(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    payload = json.loads((backup_dir / ".backup-complete.json").read_text())
    payload["manifest_sha256"] = "0" * 64
    (backup_dir / ".backup-complete.json").write_text(json.dumps(payload))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="does not match Manifest.db"):
        with verifier.open_backup(backup_dir):
            pass


def test_verify_rejects_symlink_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    marker = backup_dir / ".backup-complete.json"
    real = tmp_path / "real-marker.json"
    real.write_text(marker.read_text())
    marker.unlink()
    marker.symlink_to(real)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError):
        with verifier.open_backup(backup_dir):
            pass



def test_verify_rejects_manifest_modified_after_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    conn = sqlite3.connect(backup_dir / "Manifest.db")
    conn.execute("INSERT INTO Files (fileID) VALUES ('extra')")
    conn.commit()
    conn.close()
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="does not match Manifest.db"):
        with verifier.open_backup(backup_dir):
            pass


# Restored regression coverage from the pre-receipt verifier test suite.
def _install_pyiosbackup(
    monkeypatch: pytest.MonkeyPatch, *, file_count: int = 3, product_version: str = "17.0"
):
    package = types.ModuleType("pyiosbackup"); package.__path__ = []
    backup_module = types.ModuleType("pyiosbackup.backup")
    keybag_module = types.ModuleType("pyiosbackup.keybag")
    manifest_plist_module = types.ModuleType("pyiosbackup.manifest_plist")
    dbs = types.ModuleType("pyiosbackup.manifest_dbs"); dbs.__path__ = []
    sqlite_module = types.ModuleType("pyiosbackup.manifest_dbs.sqlite3")
    mbdb_module = types.ModuleType("pyiosbackup.manifest_dbs.mbdb")
    connections = []
    class FakeManifestPlist:
        def __init__(self, data):
            self.is_encrypted = data["IsEncrypted"]
            self.product_version = Version(product_version)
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
            assert key in (b"manifest-key", b"payload-key")
            return data
    class FakeManifestDbSqlite3: pass
    class FakeManifestDbMbdb:
        @classmethod
        def from_path(cls, *args):
            raise AssertionError("modern test backup should use SQLite")
    class FakeBackup:
        def __init__(self, path, manifest_db, manifest, status, info, keybag):
            self.path = Path(path)
            self.target_identifier = info["Target Identifier"]
            self.is_encrypted = False
            self.keybag = FakeKeybag()
            self.entries = []
            for index in range(file_count):
                file_id = f"{index + 1:040x}"
                plaintext = f"payload-{index}".encode()
                padding_size = 16 - (len(plaintext) % 16)
                encrypted = plaintext
                payload_path = self.path / file_id[:2] / file_id
                payload_path.parent.mkdir(parents=True, exist_ok=True)
                payload_path.write_bytes(encrypted)
                self.entries.append(SimpleNamespace(
                    file_id=file_id,
                    mode=stat.S_IFREG | 0o600,
                    size=len(plaintext),
                    encryption_key=b"payload-key",
                ))
        def iter_entries(self):
            return iter(self.entries)
        def iter_files(self):
            return self.iter_entries()
    backup_module.Backup = FakeBackup
    keybag_module.Keybag = FakeKeybag
    manifest_plist_module.ManifestPlist = FakeManifestPlist
    sqlite_module.ManifestDbSqlite3 = FakeManifestDbSqlite3
    mbdb_module.ManifestDbMbdb = FakeManifestDbMbdb
    package.backup, package.keybag = backup_module, keybag_module
    package.manifest_plist, package.manifest_dbs = manifest_plist_module, dbs
    dbs.sqlite3, dbs.mbdb = sqlite_module, mbdb_module
    for name, module in (
        ("pyiosbackup", package), ("pyiosbackup.backup", backup_module),
        ("pyiosbackup.keybag", keybag_module), ("pyiosbackup.manifest_plist", manifest_plist_module),
        ("pyiosbackup.manifest_dbs", dbs), ("pyiosbackup.manifest_dbs.sqlite3", sqlite_module),
        ("pyiosbackup.manifest_dbs.mbdb", mbdb_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    real_connect = sqlite3.connect
    def capture_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs); connections.append(connection); return connection
    monkeypatch.setattr("iphone_backup.verification.sqlite3.connect", capture_connect)
    return connections

def _legacy_test_backup(path: Path, *, encrypted: bool = True) -> Path:
    path.mkdir()
    _write_plist(path / "Status.plist", {"State": "Complete", "SnapshotState": "finished"})
    _write_plist(path / "Info.plist", {"Unique Identifier": "device-1", "Target Identifier": "device-1"})
    _write_plist(path / "Manifest.plist", {"IsEncrypted": encrypted})
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Files (fileID TEXT)")
    (path / "Manifest.db").write_bytes(connection.serialize()); connection.close()
    _write_completion_marker(path, udid="device-1")
    return path

def test_verifier_uses_in_memory_manifest_and_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    connections = _install_pyiosbackup(monkeypatch); calls = []
    monkeypatch.setattr("iphone_backup.verification.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)) or SimpleNamespace(stdout="test-secret\n"))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    evidence = verifier.verify(backup_path)
    assert evidence.level is VerificationLevel.PAYLOAD_AUDIT
    assert evidence.manifest_ok is True and evidence.file_count == 3
    assert "Full payload audit passed" in evidence.details
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError): connections[0].execute("SELECT 1")
    command, kwargs = calls[0]
    assert command == ["/usr/bin/secret-tool", "lookup", "service", "iphone-backup", "device", "device-1"]
    assert kwargs["capture_output"] is True and "test-secret" not in command

def test_verifier_closes_in_memory_manifest_when_iteration_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    connections = _install_pyiosbackup(monkeypatch)
    class BrokenBackup:
        def __init__(self, path, manifest_db, manifest, status, info, keybag): self.target_identifier = info["Target Identifier"]
        def iter_entries(self): raise RuntimeError("iteration failed")
    monkeypatch.setattr(sys.modules["pyiosbackup.backup"], "Backup", BrokenBackup)
    monkeypatch.setattr("iphone_backup.verification.subprocess.run", lambda *a, **k: SimpleNamespace(stdout="test-secret\n"))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    with pytest.raises(VerificationError, match="payload audit"): verifier.verify(backup_path)
    with pytest.raises(sqlite3.ProgrammingError): connections[0].execute("SELECT 1")

def test_verifier_rejects_unencrypted_backup_before_keyring_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup", encrypted=False)
    monkeypatch.setattr("iphone_backup.verification.subprocess.run", lambda *a, **k: pytest.fail("keyring should not be queried"))
    with pytest.raises(VerificationError, match="does not declare encryption"):
        EncryptedBackupVerifier(VerificationConfig(device_udid="device-1")).verify(backup_path)

def test_verifier_rejects_empty_keyring_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup"); _install_pyiosbackup(monkeypatch)
    monkeypatch.setattr("iphone_backup.verification.subprocess.run", lambda *a, **k: SimpleNamespace(stdout="\n"))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    with pytest.raises(VerificationError, match="empty backup password"): verifier.verify(backup_path)

def test_verifier_rejects_missing_metadata(tmp_path: Path) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    (backup_path / "Info.plist").unlink()
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="missing required files"):
        with verifier.open_backup(backup_path):
            pass

def test_verifier_rejects_wrong_device_identity(tmp_path: Path) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="differs from verifier configuration"):
        verifier.verify(backup_path, device_udid="device-2")

def test_verifier_rejects_symlinked_manifest_metadata(tmp_path: Path) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup"); target = tmp_path / "outside.plist"
    target.write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (backup_path / "Manifest.plist").unlink(); (backup_path / "Manifest.plist").symlink_to(target)
    with pytest.raises(VerificationError, match="not a regular file"):
        EncryptedBackupVerifier(VerificationConfig(device_udid="device-1")).verify(backup_path)

def test_verifier_rejects_backup_from_different_iphone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    _write_plist(backup_path / "Info.plist", {"Unique Identifier": "other-device", "Target Identifier": "other-device"})
    monkeypatch.setattr("iphone_backup.verification.subprocess.run", lambda *a, **k: pytest.fail("wrong-device backup must fail before keyring lookup"))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    with pytest.raises(VerificationError, match="does not identify the expected iPhone"): verifier.verify(backup_path)

def test_manifest_sqlite_temp_store_is_memory_only() -> None:
    connection = EncryptedBackupVerifier._new_manifest_connection()
    try: assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally: connection.close()

def test_verify_accepts_valid_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    digest = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))._require_completion_marker(backup_dir, "00008110-001234567890001E")
    assert isinstance(digest, str) and len(digest) == 64

def test_verify_candidate_passes_without_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_dir = _make_fake_backup(tmp_path); (backup_dir / ".backup-complete.json").unlink()
    _install_pyiosbackup(monkeypatch)
    monkeypatch.setattr("iphone_backup.verification.subprocess.run", lambda *a, **k: SimpleNamespace(stdout="test-secret\n"))
    evidence = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E", secret_tool="/usr/bin/secret-tool")).verify_candidate(backup_dir, "00008110-001234567890001E")
    assert evidence.level is VerificationLevel.PAYLOAD_AUDIT and evidence.file_count == 3


def _payload_audit_fixture(tmp_path: Path, *, data: bytes = b"payload") -> tuple[EncryptedBackupVerifier, Path, object]:
    backup = tmp_path / "payload-backup"
    backup.mkdir()
    file_id = "ab" + "1" * 38
    payload = backup / file_id[:2] / file_id
    payload.parent.mkdir()
    payload.write_bytes(data)
    entry = SimpleNamespace(
        file_id=file_id,
        mode=stat.S_IFREG | 0o600,
        size=len(data),
        encryption_key=b"",
        sha256=hashlib.sha256(data).hexdigest(),
    )
    fake = SimpleNamespace(
        is_encrypted=False,
        iter_entries=lambda: iter([entry]),
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    return verifier, backup, fake


def test_payload_audit_accepts_complete_manifest_payload(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    count, total, details = verifier._audit_payload(fake, backup)
    assert count == 1 and total == len(b"payload")
    assert "no orphan payload files" in details


def test_payload_audit_rejects_missing_payload(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    next(backup.glob("ab/*")).unlink()
    with pytest.raises(VerificationError, match="missing or unreadable"):
        verifier._audit_payload(fake, backup)


def test_payload_audit_rejects_truncated_payload(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    payload = next(backup.glob("ab/*"))
    payload.write_bytes(b"x")
    with pytest.raises(VerificationError, match="size differs"):
        verifier._audit_payload(fake, backup)


def test_payload_audit_does_not_compare_unavailable_manifest_hash(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    entry = next(fake.iter_entries())
    entry.sha256 = "0" * 64
    count, total, details = verifier._audit_payload(fake, backup)
    assert count == 1 and total == len(b"payload")
    assert "verified by size only" in details
    assert "no per-file content hash" in details


def test_payload_audit_rejects_unreadable_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    payload = next(backup.glob("ab/*"))
    real_open = os.open
    def denied(path, flags, *args, **kwargs):
        if Path(path).name == payload.name and kwargs.get("dir_fd") is not None:
            raise PermissionError("test unreadable")
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr("iphone_backup.verification.os.open", denied)
    with pytest.raises(VerificationError, match="missing or unreadable"):
        verifier._audit_payload(fake, backup)


def test_payload_audit_rejects_orphan_payload_file(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    orphan_id = "cd" + "2" * 38
    orphan = backup / orphan_id[:2] / orphan_id
    orphan.parent.mkdir()
    orphan.write_bytes(b"orphan")
    with pytest.raises(VerificationError, match="unreferenced payload"):
        verifier._audit_payload(fake, backup)


def test_payload_audit_rejects_symlink_payload(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    payload = next(backup.glob("ab/*"))
    target = tmp_path / "outside"
    target.write_bytes(b"payload")
    payload.unlink()
    payload.symlink_to(target)
    with pytest.raises(VerificationError):
        verifier._audit_payload(fake, backup)

def test_verify_still_requires_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path); (backup_dir / ".backup-complete.json").unlink()
    with pytest.raises(VerificationError, match="no completion receipt"):
        with EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E")).open_backup(backup_dir): pass

def test_verify_rejects_hardlinked_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path); marker = backup_dir / ".backup-complete.json"; other = tmp_path / "receipt-copy.json"
    other.write_bytes(marker.read_bytes()); marker.unlink(); os.link(other, marker)
    with pytest.raises(VerificationError, match="single-link"):
        with EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E")).open_backup(backup_dir): pass

def test_verify_rejects_oversized_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path); (backup_dir / ".backup-complete.json").write_bytes(b" " * 65537)
    with pytest.raises(VerificationError, match="unexpectedly large"):
        with EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E")).open_backup(backup_dir): pass

def test_verify_rejects_malformed_json(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path); (backup_dir / ".backup-complete.json").write_text("not json")
    with pytest.raises(VerificationError, match="unreadable"):
        with EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E")).open_backup(backup_dir): pass

def test_verify_rejects_wrong_udid(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path); payload = json.loads((backup_dir / ".backup-complete.json").read_text())
    payload["backup_udid"] = "different-device"; (backup_dir / ".backup-complete.json").write_text(json.dumps(payload))
    with pytest.raises(VerificationError, match="different iPhone"):
        with EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E")).open_backup(backup_dir): pass


def test_verifier_rejects_hardlinked_manifest_db(tmp_path: Path) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    other = tmp_path / "manifest-copy.db"
    other.write_bytes((backup_path / "Manifest.db").read_bytes())
    (backup_path / "Manifest.db").unlink()
    os.link(other, backup_path / "Manifest.db")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="single-link"):
        verifier.verify_candidate(backup_path)


def test_verifier_rejects_hardlinked_required_plist(tmp_path: Path) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    other = tmp_path / "info-copy.plist"
    other.write_bytes((backup_path / "Info.plist").read_bytes())
    (backup_path / "Info.plist").unlink()
    os.link(other, backup_path / "Info.plist")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    with pytest.raises(VerificationError, match="single-link"):
        verifier.verify_candidate(backup_path)


def test_verifier_rejects_manifest_fifo_without_blocking(tmp_path: Path) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    (backup_path / "Manifest.db").unlink()
    os.mkfifo(backup_path / "Manifest.db")
    with pytest.raises(VerificationError, match="not a regular file"):
        EncryptedBackupVerifier._read_manifest_bytes(backup_path)


def test_verifier_rejects_legacy_mbdb_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    _install_pyiosbackup(monkeypatch)
    class LegacyManifest:
        def __init__(self, data):
            self.is_encrypted = data["IsEncrypted"]
            self.product_version = Version("10.0")
            self.manifest_key = b"manifest-key"
        @classmethod
        def from_path(cls, path):
            return cls(plistlib.loads(Path(path).read_bytes()))
    monkeypatch.setattr(sys.modules["pyiosbackup.manifest_plist"], "ManifestPlist", LegacyManifest)
    monkeypatch.setattr("iphone_backup.verification.subprocess.run", lambda *a, **k: SimpleNamespace(stdout="test-secret\n"))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    with pytest.raises(VerificationError, match="unsupported iOS version; only iOS 15.4 and newer is supported"):
        verifier.verify_candidate(backup_path)


def test_truncated_xml_plist_is_normalized_to_verification_error(tmp_path: Path) -> None:
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig, VerificationError

    path = tmp_path / "Manifest.plist"
    path.write_bytes(b"<?xml version='1.0'?><plist><dict><key>broken</key>")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    with pytest.raises(VerificationError, match="metadata is unreadable"):
        verifier._load_plist_safe(path)


def test_nonblocking_plist_read_eagain_is_normalized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.verification as verification
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig, VerificationError

    path = tmp_path / "Info.plist"
    path.write_bytes(b"regular plist")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    monkeypatch.setattr(verification.os, "read", lambda *args: (_ for _ in ()).throw(BlockingIOError()))
    with pytest.raises(VerificationError, match="unexpected EAGAIN"):
        verifier._load_plist_safe(path)


def test_missing_manifest_db_reports_unsupported_mbdb_hint(tmp_path: Path) -> None:
    import plistlib
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig, VerificationError

    device_udid = "0123456789abcdef0123456789abcdef01234567"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
    (backup_dir / "Info.plist").write_bytes(
        plistlib.dumps({"Unique Identifier": device_udid})
    )
    (backup_dir / "Status.plist").write_bytes(
        plistlib.dumps({"SnapshotState": "finished"})
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=device_udid))
    with pytest.raises(VerificationError, match="MBDB-format backups"):
        with verifier._open_candidate(backup_dir, device_udid):
            pass


def test_mbdb_version_rejected_before_password_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import plistlib
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig, VerificationError

    device_udid = "0123456789abcdef0123456789abcdef01234567"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "Manifest.plist").write_bytes(
        plistlib.dumps({"IsEncrypted": True, "Lockdown": {"ProductVersion": "10.2"}})
    )
    (backup_dir / "Info.plist").write_bytes(
        plistlib.dumps({"Unique Identifier": device_udid})
    )
    (backup_dir / "Status.plist").write_bytes(
        plistlib.dumps({"SnapshotState": "finished"})
    )
    (backup_dir / "Manifest.db").write_bytes(b"not-used")
    import sys
    import types
    from packaging.version import Version

    class FakeManifestPlist:
        def __init__(self, data):
            self._data = data

        @property
        def product_version(self):
            return Version(self._data["Lockdown"]["ProductVersion"])

        @property
        def is_encrypted(self):
            return self._data["IsEncrypted"]

    package = types.ModuleType("pyiosbackup")
    package.__path__ = []
    backup_module = types.ModuleType("pyiosbackup.backup")
    backup_module.Backup = object
    keybag_module = types.ModuleType("pyiosbackup.keybag")
    keybag_module.Keybag = object
    manifest_dbs_module = types.ModuleType("pyiosbackup.manifest_dbs")
    manifest_dbs_module.__path__ = []
    sqlite_module = types.ModuleType("pyiosbackup.manifest_dbs.sqlite3")
    sqlite_module.ManifestDbSqlite3 = object
    manifest_plist_module = types.ModuleType("pyiosbackup.manifest_plist")
    manifest_plist_module.ManifestPlist = FakeManifestPlist
    monkeypatch.setitem(sys.modules, "pyiosbackup", package)
    monkeypatch.setitem(sys.modules, "pyiosbackup.backup", backup_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.keybag", keybag_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.manifest_dbs", manifest_dbs_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.manifest_dbs.sqlite3", sqlite_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.manifest_plist", manifest_plist_module)

    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=device_udid))
    monkeypatch.setattr(
        verifier, "_password",
        lambda: pytest.fail("password lookup must not occur for unsupported MBDB backups"),
    )
    with pytest.raises(VerificationError, match="unsupported iOS version; only iOS 15.4 and newer is supported"):
        with verifier._open_candidate(backup_dir, device_udid):
            pass

def test_oversized_manifest_plist_is_rejected_before_reading(tmp_path: Path) -> None:
    path = tmp_path / "Manifest.plist"
    with path.open("wb") as stream:
        stream.truncate(4 * 1024 * 1024 + 1)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    with pytest.raises(VerificationError, match="unexpectedly large: Manifest.plist"):
        verifier._load_plist_safe(path)


def test_normal_size_plist_still_loads_with_size_cap(tmp_path: Path) -> None:
    path = tmp_path / "Manifest.plist"
    _write_plist(path, {"IsEncrypted": True})
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    assert verifier._load_plist_safe(path) == {"IsEncrypted": True}


def test_plist_close_error_does_not_mask_primary_parse_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.verification as verification
    path = tmp_path / "Manifest.plist"
    path.write_bytes(b"not a plist")
    original_close = verification.os.close

    def close_then_raise(fd: int) -> None:
        original_close(fd)
        raise OSError("injected close failure")

    monkeypatch.setattr(verification.os, "close", close_then_raise)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    with pytest.raises(VerificationError, match="metadata is unreadable"):
        verifier._load_plist_safe(path)


def test_payload_audit_rejects_hardlinked_payload(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    payload = next(backup.glob("ab/*"))
    os.link(payload, tmp_path / "outside-hardlink")
    with pytest.raises(VerificationError, match="single-link"):
        verifier._audit_payload(fake, backup)


def test_payload_audit_rejects_invalid_file_identifier(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    next(fake.iter_entries()).file_id = "x"
    with pytest.raises(VerificationError, match="invalid or unresolved"):
        verifier._audit_payload(fake, backup)


def test_payload_audit_skips_directory_and_symlink_manifest_entries(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    regular = next(fake.iter_entries())
    directory = SimpleNamespace(file_id="directory-entry", mode=stat.S_IFDIR | 0o700, size=0)
    symlink = SimpleNamespace(file_id="symlink-entry", mode=stat.S_IFLNK | 0o777, size=0)
    fake.iter_entries = lambda: iter([regular, directory, symlink])
    count, total, _details = verifier._audit_payload(fake, backup)
    assert count == 1 and total == len(b"payload")


def test_verifier_rejects_ios_below_15_4_before_keyring_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    _install_pyiosbackup(monkeypatch, product_version="15.3")
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: pytest.fail("unsupported iOS must fail before keyring lookup"),
    )
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool")
    )
    with pytest.raises(
        VerificationError,
        match="unsupported iOS version; only iOS 15.4 and newer is supported",
    ):
        verifier.verify_candidate(backup_path, "device-1")


def test_encrypted_manifest_without_payload_is_not_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    _install_pyiosbackup(monkeypatch, file_count=0)
    monkeypatch.setattr(
        "iphone_backup.verification.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="test-secret\n"),
    )
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool")
    )
    with pytest.raises(VerificationError, match="contains no files"):
        verifier.verify_candidate(backup_path, "device-1")



@pytest.mark.parametrize(
    ("level", "manifest_ok", "file_count", "payload_audit_ok", "expected"),
    [
        (VerificationLevel.ENCRYPTED_MANIFEST, True, 3, False, False),
        (VerificationLevel.PAYLOAD_AUDIT, True, 3, False, True),
        (VerificationLevel.PHYSICAL_RESTORE, True, 3, True, True),
        (VerificationLevel.ENCRYPTED_MANIFEST, False, 3, False, False),
        (VerificationLevel.PAYLOAD_AUDIT, True, None, False, False),
    ],
)
def test_has_payload_audit_evidence(level, manifest_ok, file_count, payload_audit_ok, expected):
    evidence = VerificationEvidence(
        level=level,
        verified_at=datetime.now(timezone.utc),
        manifest_ok=manifest_ok,
        file_count=file_count,
        payload_audit_ok=payload_audit_ok,
    )
    assert has_payload_audit_evidence(evidence) is expected


def test_info_plist_can_use_expanded_size_limit(tmp_path: Path) -> None:
    path = tmp_path / "Info.plist"
    _write_plist(path, {"padding": "x" * (4 * 1024 * 1024 + 128)})
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    with pytest.raises(VerificationError, match="unexpectedly large"):
        verifier._load_plist_safe(path)
    assert len(verifier._load_plist_safe(path, max_size=64 * 1024 * 1024)["padding"]) > 4 * 1024 * 1024


def test_audit_cache_reuses_matching_manifest_and_invalidates_changed_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    backup = tmp_path / "cache-backup"
    backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest-one")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    calls = {"audit": 0}

    @contextmanager
    def open_candidate(_path, _device_udid=None):
        yield object()

    def audit(_backup, _path):
        calls["audit"] += 1
        return 2, 10, "ok"

    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)
    first = verifier.verify_candidate(backup)
    second = verifier.verify_candidate(backup)
    assert first == second
    assert calls["audit"] == 1
    (backup / "Manifest.db").write_bytes(b"manifest-two")
    verifier.verify_candidate(backup)
    assert calls["audit"] == 2



def test_streamed_encrypted_payload_decrypts_aligned_chunks_and_checks_padding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import struct
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.keywrap import aes_key_wrap
    from cryptography.hazmat.primitives.padding import PKCS7

    wrapping_key = b"w" * 32
    file_key = b"k" * 32
    plaintext = b"large-streamed-payload-" * 100000
    padder = PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(file_key), modes.CBC(b"\x00" * 16)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    wrapped_key = aes_key_wrap(wrapping_key, file_key)
    keybag_module = types.ModuleType("pyiosbackup.keybag")
    keybag_module.encryption_key_struct = SimpleNamespace(
        parse=lambda _blob: SimpleNamespace(class_=1, key=wrapped_key)
    )
    package = types.ModuleType("pyiosbackup")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "pyiosbackup", package)
    monkeypatch.setitem(sys.modules, "pyiosbackup.keybag", keybag_module)
    file_id = "cd" + "2" * 38
    root = tmp_path / "encrypted"
    payload = root / file_id[:2] / file_id
    payload.parent.mkdir(parents=True)
    payload.write_bytes(ciphertext)
    entry = SimpleNamespace(
        file_id=file_id,
        mode=stat.S_IFREG | 0o600,
        size=len(plaintext),
        encryption_key=struct.pack("<I", 1) + wrapped_key,
    )
    backup = SimpleNamespace(
        is_encrypted=True,
        keybag=SimpleNamespace(get_key=lambda _class: wrapping_key),
    )
    result, _details = EncryptedBackupVerifier._read_payload_file(
        payload, backup, entry, root.stat().st_dev
    )
    assert result == len(plaintext)

    payload.write_bytes(ciphertext[:-16])
    with pytest.raises(VerificationError):
        EncryptedBackupVerifier._read_payload_file(
            payload, backup, entry, root.stat().st_dev
        )

    corrupted = bytearray(ciphertext)
    corrupted[-1] ^= 0x01
    payload.write_bytes(corrupted)
    with pytest.raises(VerificationError, match="invalid PKCS7 padding"):
        EncryptedBackupVerifier._read_payload_file(
            payload, backup, entry, root.stat().st_dev
        )


def test_streamed_unencrypted_large_payload_does_not_buffer_whole_file(tmp_path: Path) -> None:
    file_id = "ef" + "3" * 38
    root = tmp_path / "large"
    payload = root / file_id[:2] / file_id
    payload.parent.mkdir(parents=True)
    size = 128 * 1024 * 1024
    with payload.open("wb") as stream:
        stream.truncate(size)
    entry = SimpleNamespace(
        file_id=file_id,
        mode=stat.S_IFREG | 0o600,
        size=size,
        encryption_key=b"",
    )
    backup = SimpleNamespace(is_encrypted=False)
    result, _details = EncryptedBackupVerifier._read_payload_file(
        payload, backup, entry, root.stat().st_dev
    )
    assert result == size



def test_physical_restore_evidence_cannot_be_constructed_without_payload_audit() -> None:
    with pytest.raises(ModelError, match="requires explicit successful PAYLOAD_AUDIT"):
        VerificationEvidence(
            level=VerificationLevel.PHYSICAL_RESTORE,
            verified_at=datetime.now(timezone.utc),
            file_count=3,
            manifest_ok=True,
            payload_audit_ok=False,
        )



def test_128_mib_payload_streams_under_bounded_address_space(tmp_path: Path) -> None:
    import subprocess

    file_id = "aa" + "4" * 38
    root = tmp_path / "bounded"
    payload = root / file_id[:2] / file_id
    payload.parent.mkdir(parents=True)
    size = 128 * 1024 * 1024
    with payload.open("wb") as stream:
        stream.truncate(size)

    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from iphone_backup.verification import EncryptedBackupVerifier
payload = Path(sys.argv[1])
size = int(sys.argv[2])
backup = SimpleNamespace(is_encrypted=False)
entry = SimpleNamespace(size=size)
assert EncryptedBackupVerifier._read_payload_file(
    payload, backup, entry, payload.parents[1].stat().st_dev
)[0] == size
"""

    def limit_address_space() -> None:
        import resource
        limit = 192 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

    env = os.environ.copy()
    source_root = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = source_root + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.run(
        [sys.executable, "-c", script, str(payload), str(size)],
        check=True,
        env=env,
        preexec_fn=limit_address_space,
        timeout=30,
    )


def test_candidate_cache_does_not_bypass_receipt_requirement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    backup = tmp_path / "receipt-cache"
    backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device"))
    @contextmanager
    def open_candidate(_path, _device_udid=None, *, manifest_bytes=None):
        yield object()
    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", lambda *_args: (1, 1, "ok"))
    verifier.verify_candidate(backup)
    with pytest.raises(VerificationError, match="no completion receipt"):
        verifier.verify(backup)


def test_audit_cache_invalidates_payload_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    backup = tmp_path / "payload-cache"
    backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest")
    payload_dir = backup / "aa"
    payload_dir.mkdir()
    payload = payload_dir / ("aa" + "1" * 38)
    payload.write_bytes(b"valid")
    _write_completion_marker(backup)
    udid = "00008110-001234567890001E"
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=udid))
    calls = {"audit": 0}
    @contextmanager
    def open_candidate(_path, _device_udid=None, *, manifest_bytes=None):
        yield object()
    def audit(_backup, _path):
        calls["audit"] += 1
        if payload.stat().st_size != 5:
            raise VerificationError("payload plaintext size mismatch")
        return 1, 5, "ok"
    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)
    verifier.verify(backup)
    verifier.verify(backup)
    assert calls["audit"] == 1
    payload.write_bytes(b"changed-size")
    with pytest.raises(VerificationError, match="payload plaintext size mismatch"):
        verifier.verify(backup)
    assert calls["audit"] == 2


def test_verify_rejects_device_mismatch_before_cache_lookup(tmp_path: Path) -> None:
    backup = tmp_path / "device-cache"
    backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-one"))
    with pytest.raises(VerificationError, match="device identity differs"):
        verifier.verify(backup, "device-two")


def test_encrypted_payload_streams_under_bounded_address_space(tmp_path: Path) -> None:
    import subprocess
    import struct
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.keywrap import aes_key_wrap
    from cryptography.hazmat.primitives.padding import PKCS7
    wrapping_key = b"w" * 32
    file_key = b"k" * 32
    wrapped_key = aes_key_wrap(wrapping_key, file_key)
    size = 48 * 1024 * 1024
    payload_dir = tmp_path / "bb"
    payload_dir.mkdir()
    payload = payload_dir / ("bb" + "5" * 38)
    padder = PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(file_key), modes.CBC(b"\x00" * 16)).encryptor()
    with payload.open("wb") as stream:
        remaining = size
        while remaining:
            amount = min(1024 * 1024, remaining)
            padded = padder.update(b"x" * amount)
            if padded:
                stream.write(encryptor.update(padded))
            remaining -= amount
        stream.write(encryptor.update(padder.finalize()) + encryptor.finalize())
    script = """
import struct, sys, types
from pathlib import Path
from types import SimpleNamespace
from iphone_backup.verification import EncryptedBackupVerifier
wrapped = bytes.fromhex(sys.argv[2])
keybag = types.ModuleType("pyiosbackup.keybag")
keybag.encryption_key_struct = SimpleNamespace(parse=lambda _blob: SimpleNamespace(class_=1, key=wrapped))
package = types.ModuleType("pyiosbackup"); package.__path__ = []
sys.modules["pyiosbackup"] = package
sys.modules["pyiosbackup.keybag"] = keybag
payload = Path(sys.argv[1]); size = int(sys.argv[3])
entry = SimpleNamespace(file_id=payload.name, mode=0o100600, size=size, encryption_key=struct.pack("<I", 1) + wrapped)
backup = SimpleNamespace(is_encrypted=True, keybag=SimpleNamespace(get_key=lambda _class: b"w"*32))
assert EncryptedBackupVerifier._read_payload_file(payload, backup, entry, payload.parent.stat().st_dev)[0] == size
"""
    def limit_address_space() -> None:
        import resource
        limit = 192 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.run([sys.executable, "-c", script, str(payload), wrapped_key.hex(), str(size)],
                   check=True, env=env, preexec_fn=limit_address_space, timeout=60)


@pytest.mark.parametrize("entrypoint", ["verify_candidate", "verify"])
def test_cache_key_oserror_is_normalized_by_public_verification_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str
) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )

    def fail_cache_key(*_args, **_kwargs):
        raise PermissionError("cache metadata denied")

    monkeypatch.setattr(verifier, "_audit_cache_key", fail_cache_key)
    with pytest.raises(VerificationError, match=r"payload audit failed \(PermissionError\)"):
        getattr(verifier, entrypoint)(backup_dir)


def test_audit_cache_keeps_receipt_validation_before_cache_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    audits = 0

    def audit(_backup, _path):
        nonlocal audits
        audits += 1
        return 0, 0, "test audit"

    from contextlib import contextmanager
    @contextmanager
    def open_candidate(_path, _device_udid=None, *, manifest_bytes=None):
        yield object()

    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)
    verifier.verify(backup_dir)
    verifier.verify(backup_dir)
    assert audits == 1
    _write_completion_marker(backup_dir, writer_exit=1)
    with pytest.raises(VerificationError, match="backup writer did not exit cleanly"):
        verifier.verify(backup_dir)
    assert audits == 1


def test_audit_cache_evicts_oldest_entry_at_32_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    for index in range(32):
        key = (str(index), "manifest", "metadata", "payload", False, "device", "root")
        verifier._audit_cache[key] = VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=1,
            manifest_ok=True,
        )
    oldest = next(iter(verifier._audit_cache))
    backup_dir = _make_fake_backup(tmp_path)
    monkeypatch.setattr(
        verifier, "_audit_cache_key",
        lambda *_args, **_kwargs: ("new", "manifest", "metadata", "payload", False, "device", "root"),
    )
    monkeypatch.setattr(verifier, "_open_candidate", lambda *_args, **_kwargs: pytest.fail("expected cache miss audit context only"))
    monkeypatch.setattr(verifier, "_audit_payload", lambda *_args: (1, 0, "ok"))
    # Use a context manager compatible with _open_candidate.
    from contextlib import nullcontext
    monkeypatch.setattr(verifier, "_open_candidate", lambda *_args, **_kwargs: nullcontext(object()))
    verifier.verify_candidate(backup_dir)
    assert len(verifier._audit_cache) == 32
    assert oldest not in verifier._audit_cache



def test_audit_cache_key_normalizes_device_udid_case(tmp_path: Path) -> None:
    backup = _make_fake_backup(tmp_path)
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    upper = verifier._audit_cache_key(
        backup, require_receipt=True, device_udid="00008110-001234567890001E"
    )
    lower = verifier._audit_cache_key(
        backup, require_receipt=True, device_udid="00008110-001234567890001e"
    )
    assert upper == lower


def test_payload_audit_count_across_receipt_and_generation_marker_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    backup = _make_fake_backup(tmp_path)
    (backup / ".backup-complete.json").unlink()
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    calls = 0

    @contextmanager
    def open_candidate(_path, _device_udid=None, **_kwargs):
        yield object()

    def audit(_backup, _path):
        nonlocal calls
        calls += 1
        return 2, 10, "ok"

    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)

    verifier.verify_candidate(backup)
    _write_completion_marker(backup)
    verifier.verify(backup)
    verifier.verify(backup)
    (backup / ".iphone-backup-generation.json").write_text("generation marker")
    verifier.verify(backup)
    verifier.verify(backup)

    # Candidate evidence, receipt-backed evidence before marker publication,
    # and accepted evidence after marker publication: no repeated audit within
    # either stable publication state.
    assert calls == 3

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
    receipt_size_limit,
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
        "payload_hashes": {},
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
    receipt_path = path / ".backup-complete.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["payload_hashes"] = {
        f"{index + 1:040x}": hashlib.sha256(f"payload-{index}".encode()).hexdigest()
        for index in range(3)
    }
    receipt_path.write_text(json.dumps(receipt))
    return path

def test_verifier_uses_in_memory_manifest_and_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_path = _legacy_test_backup(tmp_path / "backup")
    connections = _install_pyiosbackup(monkeypatch); calls = []
    monkeypatch.setattr("iphone_backup.verification.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)) or SimpleNamespace(stdout="test-secret\n"))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1", secret_tool="/usr/bin/secret-tool"))
    expected_hashes = {
        f"{index + 1:040x}": hashlib.sha256(f"payload-{index}".encode()).hexdigest()
        for index in range(3)
    }
    monkeypatch.setattr(
        verifier,
        "_audit_payload",
        lambda _backup, _path, *, expected_payload_hashes=None: (
            3,
            sum(len(f"payload-{i}") for i in range(3)),
            "Full payload audit passed",
            None,
        ) if expected_payload_hashes == expected_hashes else (_ for _ in ()).throw(
            VerificationError("receipt hashes differ from test payload hashes")
        ),
    )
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
    digest, payload_hashes, _receipt_size = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))._require_completion_marker(backup_dir, "00008110-001234567890001E", max_bytes=receipt_size_limit(3))
    assert isinstance(digest, str) and len(digest) == 64
    assert payload_hashes == {}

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
    count, total, details, payload_hashes = verifier._audit_payload(fake, backup)
    assert count == 1 and total == len(b"payload")
    assert "no orphan payload files" in details
    assert payload_hashes == {"ab" + "1" * 38: hashlib.sha256(b"payload").hexdigest()}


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


def test_payload_audit_hashes_actual_plaintext_not_manifest_field(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    entry = next(fake.iter_entries())
    entry.sha256 = "0" * 64
    count, total, details, payload_hashes = verifier._audit_payload(fake, backup)
    assert count == 1 and total == len(b"payload")
    assert payload_hashes[entry.file_id] == hashlib.sha256(b"payload").hexdigest()
    assert "per-payload SHA-256" in details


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

def test_verify_rejects_hardlinked_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path); marker = backup_dir / ".backup-complete.json"; other = tmp_path / "receipt-copy.json"
    other.write_bytes(marker.read_bytes()); marker.unlink(); os.link(other, marker)
    with pytest.raises(VerificationError, match="single-link"):
        with EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E")).open_backup(backup_dir): pass

def test_verify_rejects_oversized_receipt(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    with (backup_dir / ".backup-complete.json").open("wb") as stream:
        stream.truncate(64 * 1024 * 1024 + 1)
    with pytest.raises(VerificationError, match="manifest-derived size limit"):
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
    count, total, _details, _hashes = verifier._audit_payload(fake, backup)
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
    result, digest = EncryptedBackupVerifier._read_payload_file(
        payload, backup, entry, root.stat().st_dev
    )
    assert result == len(plaintext)
    assert digest == hashlib.sha256(plaintext).hexdigest()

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


def test_verify_rejects_device_mismatch_without_cache(tmp_path: Path) -> None:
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


def test_payload_mutation_after_successful_verify_is_rejected_next_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    backup = tmp_path / "payload-mutation"; backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest")
    payload_dir = backup / "aa"; payload_dir.mkdir()
    payload = payload_dir / ("aa" + "1" * 38); payload.write_bytes(b"valid")
    _write_completion_marker(backup)
    receipt = json.loads((backup / ".backup-complete.json").read_text())
    receipt["payload_hashes"] = {"aa" + "1" * 38: hashlib.sha256(b"valid").hexdigest()}
    (backup / ".backup-complete.json").write_text(json.dumps(receipt))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    @contextmanager
    def open_candidate(_path, _device_udid=None, *, manifest_bytes=None): yield object()
    def audit(_backup, _path, *, expected_payload_hashes=None):
        if payload.stat().st_size != 5: raise VerificationError("payload plaintext size mismatch")
        actual = {"aa" + "1" * 38: hashlib.sha256(payload.read_bytes()).hexdigest()}
        if expected_payload_hashes is not None and actual != expected_payload_hashes:
            raise VerificationError("payload content changed since the receipt was written")
        return 1, 5, "ok", None
    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)
    verifier.verify(backup)
    payload.write_bytes(b"changed-size")
    with pytest.raises(VerificationError, match="payload plaintext size mismatch"): verifier.verify(backup)


def test_verify_rejects_receipt_without_payload_hashes(tmp_path: Path) -> None:
    backup = _make_fake_backup(tmp_path)
    receipt_path = backup / ".backup-complete.json"
    receipt = json.loads(receipt_path.read_text())
    receipt.pop("payload_hashes")
    receipt_path.write_text(json.dumps(receipt))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="no per-payload hash map"):
        verifier._require_completion_marker(backup, "00008110-001234567890001E", max_bytes=receipt_size_limit(3))


def test_verify_rejects_same_size_payload_mutation_after_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    backup = tmp_path / "same-size-mutation"
    backup.mkdir()
    (backup / "Manifest.db").write_bytes(b"manifest")
    file_id = "aa" + "1" * 38
    payload_dir = backup / "aa"
    payload_dir.mkdir()
    payload = payload_dir / file_id
    payload.write_bytes(b"valid")
    _write_completion_marker(backup)
    receipt_path = backup / ".backup-complete.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["payload_hashes"] = {file_id: hashlib.sha256(b"valid").hexdigest()}
    receipt_path.write_text(json.dumps(receipt))
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))

    @contextmanager
    def open_candidate(_path, _device_udid=None, *, manifest_bytes=None):
        yield object()

    def audit(_backup, _path, *, expected_payload_hashes=None):
        data = payload.read_bytes()
        actual = {file_id: hashlib.sha256(data).hexdigest()}
        if expected_payload_hashes is not None and actual != expected_payload_hashes:
            raise VerificationError("payload content changed since the receipt was written")
        return 1, len(data), "ok", None

    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)
    verifier.verify(backup)
    payload.write_bytes(b"evil!")  # same length, different contents
    with pytest.raises(VerificationError, match="payload content changed since the receipt was written"):
        verifier.verify(backup)


def test_verify_on_receiptless_directory_fails(tmp_path: Path) -> None:
    backup = _make_fake_backup(tmp_path); (backup / ".backup-complete.json").unlink()
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="no completion receipt"): verifier.verify(backup)


@pytest.mark.parametrize("operation", ["fstat", "read"])
def test_receipt_io_oserror_is_normalized_to_verification_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    import iphone_backup.verification as verification_module
    backup = _make_fake_backup(tmp_path)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    receipt_fds=set(); original_open=os.open; original_fstat=os.fstat; original_read=os.read
    def tracked_open(path, flags, *args, **kwargs):
        fd=original_open(path,flags,*args,**kwargs)
        if str(path).endswith(".backup-complete.json"): receipt_fds.add(fd)
        return fd
    def failing_fstat(fd):
        if operation=="fstat" and fd in receipt_fds: raise PermissionError("receipt fstat denied")
        return original_fstat(fd)
    def failing_read(fd,size):
        if operation=="read" and fd in receipt_fds: raise PermissionError("receipt read denied")
        return original_read(fd,size)
    monkeypatch.setattr(verification_module.os,"open",tracked_open)
    monkeypatch.setattr(verification_module.os,"fstat",failing_fstat)
    monkeypatch.setattr(verification_module.os,"read",failing_read)
    with pytest.raises(VerificationError, match="completion receipt cannot"): verifier.verify(backup)


def test_metadata_stat_oserror_is_normalized_by_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup=_make_fake_backup(tmp_path)
    verifier=EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    original_lstat=Path.lstat
    def fail_status_metadata(path):
        if path==backup/"Status.plist": raise PermissionError("metadata stat denied")
        return original_lstat(path)
    monkeypatch.setattr(Path,"lstat",fail_status_metadata)
    with pytest.raises(VerificationError,match="cannot inspect backup metadata: Status.plist"): verifier.verify(backup)


def test_hash_directory_symlink_swap_is_rejected_by_descriptor_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    import iphone_backup.verification as verification_module
    backup=tmp_path/"pinned-inventory"; backup.mkdir()
    hash_dir=backup/"aa"; hash_dir.mkdir()
    outside=tmp_path/"outside"; outside.mkdir()
    verifier=EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    @contextmanager
    def open_candidate(_path,_device_udid=None): yield SimpleNamespace(iter_entries=lambda: iter(()))
    monkeypatch.setattr(verifier,"_open_candidate",open_candidate)
    original_open=os.open; swapped=False
    def swap_then_open(path,flags,*args,**kwargs):
        nonlocal swapped
        if path=="aa" and kwargs.get("dir_fd") is not None and not swapped:
            hash_dir.rmdir(); hash_dir.symlink_to(outside,target_is_directory=True); swapped=True
        return original_open(path,flags,*args,**kwargs)
    monkeypatch.setattr(verification_module.os,"open",swap_then_open)
    with pytest.raises(VerificationError,match="payload hash directory"):
        verifier._audit_payload(SimpleNamespace(iter_entries=lambda: iter(())),backup)
    assert swapped


def test_unencrypted_synthetic_backup_audits_real_payload_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig

    device_udid = "0123456789abcdef0123456789abcdef01234567"
    _install_pyiosbackup(monkeypatch, file_count=2)
    from pyiosbackup.backup import Backup
    backup_dir = tmp_path / "unencrypted-payload-audit"
    backup_dir.mkdir()
    backup = Backup(
        backup_dir, None, None, None, {"Target Identifier": device_udid}, None
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=device_udid))

    count, total, _details, payload_hashes = verifier._audit_payload(backup, backup_dir)

    assert count == 2
    assert total == len(b"payload-0") + len(b"payload-1")
    assert len(payload_hashes) == 2



def test_receipt_size_limit_is_count_derived_and_capped() -> None:
    from iphone_backup.verification import MAX_RECEIPT_BYTES, receipt_size_limit
    assert receipt_size_limit(2) == 64 * 1024 + 2 * 128 + 64 * 1024
    assert receipt_size_limit(1_000_000) == MAX_RECEIPT_BYTES


def test_verifier_rejects_receipt_over_absolute_64_mib_limit(tmp_path: Path) -> None:
    from iphone_backup.verification import MAX_RECEIPT_BYTES, receipt_size_limit
    backup = _make_fake_backup(tmp_path)
    receipt = backup / ".backup-complete.json"
    with receipt.open("r+b") as stream:
        stream.truncate(MAX_RECEIPT_BYTES + 1)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="manifest-derived size limit"):
        verifier._require_completion_marker(
            backup, "00008110-001234567890001E", max_bytes=MAX_RECEIPT_BYTES
        )


def test_verifier_rejects_receipt_over_small_manifest_derived_limit(tmp_path: Path) -> None:
    from iphone_backup.verification import receipt_size_limit
    backup = _make_fake_backup(tmp_path)
    receipt = backup / ".backup-complete.json"
    limit = receipt_size_limit(2)
    with receipt.open("r+b") as stream:
        stream.truncate(limit + 1)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="00008110-001234567890001E"))
    with pytest.raises(VerificationError, match="manifest-derived size limit"):
        verifier._require_completion_marker(
            backup, "00008110-001234567890001E", max_bytes=limit
        )

def test_persisted_acceptance_checks_receipt_and_manifest_without_payload_decryption(
    tmp_path: Path,
) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    receipt_path = backup_dir / ".backup-complete.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["payload_hashes"] = {"a" * 40: "b" * 64}
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )

    verifier.verify_persisted_acceptance(
        backup_dir, expected_file_count=1
    )
    with pytest.raises(VerificationError, match="payload count differs"):
        verifier.verify_persisted_acceptance(
            backup_dir, expected_file_count=2
        )


def test_verify_rejects_manifest_digest_before_payload_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    receipt = json.loads((backup_dir / ".backup-complete.json").read_text())
    receipt["manifest_sha256"] = "0" * 64
    (backup_dir / ".backup-complete.json").write_text(json.dumps(receipt))
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )

    def forbidden_audit(*_args, **_kwargs):
        raise AssertionError("payload audit must not run after manifest digest mismatch")

    monkeypatch.setattr(verifier, "_audit_payload", forbidden_audit)
    with pytest.raises(VerificationError, match="does not match Manifest.db"):
        verifier.verify(backup_dir)

def test_payload_audit_compares_receipt_hashes_without_building_second_map(tmp_path: Path) -> None:
    verifier, backup, fake = _payload_audit_fixture(tmp_path)
    entry = next(fake.iter_entries())
    expected = {entry.file_id: hashlib.sha256(b"payload").hexdigest()}

    count, total, _details, returned_hashes = verifier._audit_payload(
        fake, backup, expected_payload_hashes=expected
    )

    assert count == 1 and total == len(b"payload")
    assert returned_hashes is None

    with pytest.raises(VerificationError, match="payload content changed since the receipt"):
        verifier._audit_payload(
            fake,
            backup,
            expected_payload_hashes={entry.file_id: "0" * 64},
        )

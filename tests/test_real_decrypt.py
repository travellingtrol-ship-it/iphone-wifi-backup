from __future__ import annotations

import hashlib
import plistlib
import sqlite3
import stat
import struct
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.keywrap import aes_key_wrap
from cryptography.hazmat.primitives.padding import PKCS7

from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig


def _tag(name: bytes, value: bytes) -> bytes:
    return name + len(value).to_bytes(4, "big") + value


def _tag_int(name: bytes, value: int) -> bytes:
    return _tag(name, value.to_bytes(4, "big"))


def _encrypt_cbc(key: bytes, plaintext: bytes, *, pad: bool) -> bytes:
    if pad:
        padder = PKCS7(128).padder()
        plaintext = padder.update(plaintext) + padder.finalize()
    assert len(plaintext) % 16 == 0
    encryptor = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).encryptor()
    return encryptor.update(plaintext) + encryptor.finalize()


def _make_keybag(password: str) -> tuple[bytes, bytes, bytes]:
    import hashlib

    salt = b"s" * 20
    password_salt = b"p" * 20
    password_iterations = 2
    iterations = 2
    intermediate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), password_salt, password_iterations, 32
    )
    wrapping_key = hashlib.pbkdf2_hmac("sha1", intermediate, salt, iterations, 32)
    class_key = b"c" * 32
    manifest_key = b"m" * 32
    keybag = b"".join((
        _tag_int(b"VERS", 5),
        _tag_int(b"TYPE", 1),
        _tag(b"UUID", b"u" * 16),
        _tag(b"HMCK", b"h" * 40),
        _tag_int(b"WRAP", 0),
        _tag(b"SALT", salt),
        _tag_int(b"ITER", iterations),
        _tag_int(b"DPWT", 1),
        _tag_int(b"DPIC", password_iterations),
        _tag(b"DPSL", password_salt),
        _tag(b"UUID", b"k" * 16),
        _tag_int(b"CLAS", 1),
        _tag_int(b"WRAP", 3),
        _tag_int(b"KTYP", 0),
        _tag(b"WPKY", aes_key_wrap(wrapping_key, class_key)),
    ))
    wrapped_manifest_key = struct.pack("<I", 1) + aes_key_wrap(class_key, manifest_key)
    return keybag, wrapped_manifest_key, class_key


def _make_real_encrypted_backup(path: Path, device_udid: str, password: str, monkeypatch: pytest.MonkeyPatch) -> tuple[str, bytes]:
    from bpylist2 import archiver
    from pyiosbackup.manifest_dbs.sqlite3 import MBFile

    path.mkdir()
    keybag, wrapped_manifest_key, class_key = _make_keybag(password)
    file_id = "aa" + "1" * 38
    plaintext_payload = b"real pyiosbackup decrypt path"
    payload_key = b"f" * 32
    wrapped_payload_key = struct.pack("<I", 1) + aes_key_wrap(class_key, payload_key)
    encrypted_payload = _encrypt_cbc(payload_key, plaintext_payload, pad=True)
    payload_path = path / file_id[:2] / file_id
    payload_path.parent.mkdir()
    payload_path.write_bytes(encrypted_payload)

    def encode_mbfile(self, archive):
        archive.encode("RelativePath", self.relative_path)
        archive.encode("LastModified", self.last_modified)
        archive.encode("LastStatusChange", self.last_status_change)
        archive.encode("Birth", self.created)
        archive.encode("Size", self.size)
        archive.encode("Mode", self.mode)
        archive.encode("GroupID", self.group_id)
        archive.encode("UserID", self.user_id)
        archive.encode("EncryptionKey", archiver.NSMutableData(self.encryption_key))

    monkeypatch.setattr(MBFile, "encode_archive", encode_mbfile, raising=False)
    archived_entry = archiver.archive(MBFile(
        relative_path="Test.txt",
        last_modified=1,
        last_status_change=1,
        created=1,
        size=len(plaintext_payload),
        mode=stat.S_IFREG | 0o600,
        group_id=501,
        user_id=501,
        encryption_key=wrapped_payload_key,
    ))

    manifest_db_path = path / "plain-manifest.db"
    connection = sqlite3.connect(manifest_db_path)
    connection.execute("PRAGMA page_size=4096")
    connection.execute(
        "CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)"
    )
    connection.execute(
        "INSERT INTO Files (fileID, domain, relativePath, flags, file) VALUES (?, ?, ?, ?, ?)",
        (file_id, "MyTestDomain", "Test.txt", 1, archived_entry),
    )
    connection.commit()
    connection.execute("VACUUM")
    connection.close()
    plaintext_manifest = manifest_db_path.read_bytes()
    manifest_db_path.unlink()
    assert len(plaintext_manifest) % 16 == 0
    manifest_key = b"m" * 32
    (path / "Manifest.db").write_bytes(
        _encrypt_cbc(manifest_key, plaintext_manifest, pad=False)
    )
    (path / "Manifest.plist").write_bytes(plistlib.dumps({
        "BackupKeyBag": keybag,
        "IsEncrypted": True,
        "ManifestKey": wrapped_manifest_key,
        "Lockdown": {"ProductVersion": "17.0"},
    }))
    (path / "Info.plist").write_bytes(plistlib.dumps({
        "Unique Identifier": device_udid,
        "Target Identifier": device_udid,
    }))
    (path / "Status.plist").write_bytes(plistlib.dumps({
        "SnapshotState": "finished",
        "Version": "17.0",
    }))
    return file_id, plaintext_payload


def test_real_pyiosbackup_encrypted_manifest_and_payload_decrypt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pyiosbackup")
    pytest.importorskip("bpylist2")
    device_udid = "0123456789abcdef0123456789abcdef01234567"
    password = "round15-integration-password"
    backup_path = tmp_path / "real-encrypted-backup"
    file_id, plaintext = _make_real_encrypted_backup(backup_path, device_udid, password, monkeypatch)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=device_udid))
    monkeypatch.setattr(verifier, "_password", lambda: password)

    evidence, payload_hashes = verifier.verify_candidate_with_hashes(backup_path, device_udid)

    assert evidence.file_count == 1
    assert evidence.level.value == "payload_audit"
    assert payload_hashes == {file_id: hashlib.sha256(plaintext).hexdigest()}

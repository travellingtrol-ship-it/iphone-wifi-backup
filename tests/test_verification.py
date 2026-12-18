from __future__ import annotations

import json
import plistlib
import sqlite3
from pathlib import Path

import pytest

from iphone_backup.models import VerificationLevel
from iphone_backup.verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
)


def _write_plist(path: Path, data: dict) -> None:
    with path.open("wb") as stream:
        plistlib.dump(data, stream)


def _write_completion_marker(
    backup_dir: Path,
    *,
    writer_exit: int = 0,
    udid: str = "00008110-001234567890001E",
) -> None:
    payload = {
        "schema": 1,
        "writer_exit": writer_exit,
        "backup_udid": udid,
        "finished_at": "2026-12-18T00:00:00+00:00",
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
        verifier.open_backup(backup_dir).__enter__()


def test_verify_rejects_unfinished_snapshot_state(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path, snapshot_state="in_progress")
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="not marked finished"):
        verifier.open_backup(backup_dir).__enter__()


def test_verify_rejects_missing_completion_marker(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    (backup_dir / ".backup-complete.json").unlink()
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="no completion receipt"):
        verifier.open_backup(backup_dir).__enter__()


def test_verify_rejects_failed_writer_exit(tmp_path: Path) -> None:
    backup_dir = _make_fake_backup(tmp_path)
    _write_completion_marker(backup_dir, writer_exit=1)
    verifier = EncryptedBackupVerifier(
        VerificationConfig(device_udid="00008110-001234567890001E")
    )
    with pytest.raises(VerificationError, match="did not exit cleanly"):
        verifier.open_backup(backup_dir).__enter__()

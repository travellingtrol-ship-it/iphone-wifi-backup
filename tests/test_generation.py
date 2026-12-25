from datetime import datetime, timezone
import os
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.generation import (
    GenerationError,
    GenerationMarker,
    MARKER_NAME,
    MAX_MARKER_BYTES,
    read_marker,
    require_generation,
    write_marker,
)
from iphone_backup.models import Slot, VerificationEvidence, VerificationLevel


def marker() -> GenerationMarker:
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    return GenerationMarker(
        generation_uuid=str(uuid4()),
        transaction_id=str(uuid4()),
        slot=Slot.A,
        device_udid="test-device-udid",
        backup_format="mobilebackup2",
        tool_version="test-version",
        created_at=now,
        full_backup=True,
        parent_uuid=None,
        verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=now,
            file_count=42,
            manifest_ok=True,
        ),
    )


def test_generation_marker_round_trip_and_identity_check(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    expected = marker()
    write_marker(root, expected)
    assert read_marker(root) == expected
    assert require_generation(
        root,
        generation_uuid=expected.generation_uuid,
        transaction_id=expected.transaction_id,
        slot=Slot.A,
    ) == expected


def test_generation_marker_cannot_be_overwritten(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    write_marker(root, marker())
    with pytest.raises(GenerationError, match="already exists"):
        write_marker(root, marker())


def test_generation_marker_symlink_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    target = tmp_path / "target"
    target.write_text("{}")
    (root / MARKER_NAME).symlink_to(target)
    with pytest.raises(GenerationError, match="single-link regular file"):
        read_marker(root)


def test_wrong_generation_uuid_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    actual = marker()
    write_marker(root, actual)
    with pytest.raises(GenerationError, match="UUID does not match"):
        require_generation(
            root,
            generation_uuid=str(uuid4()),
            transaction_id=actual.transaction_id,
            slot=Slot.A,
        )


def test_write_marker_does_not_follow_generation_root_replaced_by_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    parked = tmp_path / "candidate-real"
    outside = tmp_path / "outside"
    outside.mkdir()
    real_open = os.open
    swapped = False

    def swap_root_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if Path(path) == root and not swapped:
            root.rename(parked)
            root.symlink_to(outside, target_is_directory=True)
            swapped = True
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("iphone_backup.generation.os.open", swap_root_before_open)
    with pytest.raises(GenerationError, match="safely open"):
        write_marker(root, marker())

    assert not (outside / MARKER_NAME).exists()
    assert not (parked / MARKER_NAME).exists()


def test_read_marker_does_not_follow_generation_root_replaced_by_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    expected = marker()
    write_marker(root, expected)
    parked = tmp_path / "candidate-real"
    outside = tmp_path / "outside"
    outside.mkdir()
    write_marker(outside, marker())
    real_open = os.open
    swapped = False

    def swap_root_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if Path(path) == root and not swapped:
            root.rename(parked)
            root.symlink_to(outside, target_is_directory=True)
            swapped = True
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("iphone_backup.generation.os.open", swap_root_before_open)
    with pytest.raises(GenerationError, match="safely open"):
        read_marker(root)


def test_marker_publication_crash_window_leaves_single_link_recoverable_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    expected = marker()
    real_fsync = os.fsync

    def fail_directory_fsync(fd: int) -> None:
        if os.path.isdir(f"/proc/self/fd/{fd}"):
            raise OSError("simulated crash after marker rename")
        real_fsync(fd)

    monkeypatch.setattr("iphone_backup.generation.os.fsync", fail_directory_fsync)
    with pytest.raises(GenerationError, match="cannot durably write"):
        write_marker(root, expected)

    marker_path = root / MARKER_NAME
    assert marker_path.stat().st_nlink == 1
    assert read_marker(root) == expected
    assert not list(root.glob(f".{MARKER_NAME}.*.tmp"))


def test_read_marker_wraps_json_integer_limit_value_error(tmp_path: Path) -> None:
    root = tmp_path / "generation"
    root.mkdir()
    (root / MARKER_NAME).write_text(
        '{"schema_version":1,"oversized":' + ("9" * 4301) + '}',
        encoding="utf-8",
    )
    with pytest.raises(GenerationError, match="cannot read generation marker"):
        read_marker(root)


def test_write_marker_rejects_oversized_payload_before_publication(tmp_path: Path) -> None:
    root = tmp_path / "generation"
    root.mkdir()
    original = marker()
    oversized = GenerationMarker(
        generation_uuid=original.generation_uuid,
        transaction_id=original.transaction_id,
        slot=original.slot,
        device_udid=original.device_udid,
        backup_format=original.backup_format,
        tool_version="x" * (MAX_MARKER_BYTES + 100),
        created_at=original.created_at,
        full_backup=original.full_backup,
        parent_uuid=None,
        verification=original.verification,
        durability=None,
    )
    with pytest.raises(GenerationError, match="exceeds maximum size"):
        write_marker(root, oversized)
    assert not (root / MARKER_NAME).exists()

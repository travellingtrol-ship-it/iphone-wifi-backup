from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.generation import (
    GenerationError,
    GenerationMarker,
    MARKER_NAME,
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

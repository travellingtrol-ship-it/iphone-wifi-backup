from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.inplace import (
    InPlaceError,
    InPlaceJournalStore,
    InPlaceRecord,
    IN_PROGRESS_MARKER_NAME,
    remove_in_progress_marker,
    write_in_progress_marker,
)


def record(*, phase: str = "PREPARING") -> InPlaceRecord:
    return InPlaceRecord(
        transaction_id=str(uuid4()),
        target_slot="B",
        anchor_slot="A",
        device_udid="test-device",
        target_path="/mnt/backup/Backup-B/test-device",
        anchor_path="/mnt/backup/Backup-A/test-device",
        previous_generation_uuid=str(uuid4()),
        candidate_generation_uuid=str(uuid4()),
        full_backup=False,
        phase=phase,
        started_at=datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc),
    )


def test_in_place_record_round_trip() -> None:
    expected = record()
    assert InPlaceRecord.from_dict(expected.to_dict()) == expected


def test_in_place_record_rejects_target_as_its_own_anchor() -> None:
    original = record()
    with pytest.raises(InPlaceError, match="must differ"):
        InPlaceRecord(
            transaction_id=original.transaction_id,
            target_slot="A",
            anchor_slot="A",
            device_udid=original.device_udid,
            target_path=original.target_path,
            anchor_path=original.anchor_path,
            previous_generation_uuid=original.previous_generation_uuid,
            candidate_generation_uuid=original.candidate_generation_uuid,
            full_backup=False,
            phase="PREPARING",
            started_at=original.started_at,
        )


def test_in_place_journal_is_durable_and_removable(tmp_path: Path) -> None:
    store = InPlaceJournalStore(tmp_path / "state" / "in-place-transaction.json")
    expected = record()
    store.save(expected)
    assert store.load() == expected
    store.clear()
    assert store.load() is None


def test_in_place_journal_rejects_symlink(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (state / "in-place-transaction.json").symlink_to(outside)
    store = InPlaceJournalStore(state / "in-place-transaction.json")
    with pytest.raises(InPlaceError, match="single-link regular file"):
        store.load()


def test_in_progress_marker_is_durable_and_removed_only_explicitly(tmp_path: Path) -> None:
    slot_root = tmp_path / "Backup-B"
    slot_root.mkdir()
    item = record()
    write_in_progress_marker(slot_root, item)
    marker = slot_root / IN_PROGRESS_MARKER_NAME
    assert marker.is_file()
    assert marker.stat().st_nlink == 1
    remove_in_progress_marker(slot_root)
    assert not marker.exists()


def test_in_progress_marker_rejects_symlink_on_removal(tmp_path: Path) -> None:
    slot_root = tmp_path / "Backup-B"
    slot_root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (slot_root / IN_PROGRESS_MARKER_NAME).symlink_to(outside)
    with pytest.raises(InPlaceError, match="single-link regular file"):
        remove_in_progress_marker(slot_root)



def test_full_preflight_counts_reclaimable_older_slot_space(tmp_path: Path) -> None:
    import logging
    from types import SimpleNamespace

    from iphone_backup.inplace import InPlaceBackupUpdater

    anchor = tmp_path / "anchor"
    anchor.mkdir()
    with (anchor / "anchor-payload").open("wb") as stream:
        stream.truncate(1024**3)
    target = tmp_path / "older-target"
    target.mkdir()
    with (target / "old-payload").open("wb") as stream:
        stream.truncate(3 * 1024**3)

    gib = 1024**3
    config = SimpleNamespace(
        state_directory=tmp_path / "state",
        initial_full_backup_estimate_bytes=350 * gib,
        min_free_bytes=1 * gib,
        storage_mountpoint=tmp_path,
    )
    updater = InPlaceBackupUpdater(
        config,
        storage_guard=SimpleNamespace(),
        state_store=SimpleNamespace(),
        verifier=SimpleNamespace(),
        free_space_probe=lambda path, now: 19 * gib,
        logger=logging.getLogger("test-in-place-preflight"),
    )

    now = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    assert updater._full_preflight(anchor, target, now)
    assert not updater._full_preflight(anchor, tmp_path / "missing-target", now)



def test_target_marker_distinguishes_empty_rebuild_required_and_verified_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import iphone_backup.generation as generation
    from iphone_backup.inplace import InPlaceBackupUpdater, TargetSlotDisposition
    from iphone_backup.models import Slot, VerificationLevel

    updater = object.__new__(InPlaceBackupUpdater)
    updater.config = SimpleNamespace(device_udid="test-device")
    checked = []
    updater.storage_guard = SimpleNamespace(
        validate_path_on_mount=lambda path: checked.append(Path(path))
    )

    empty = tmp_path / "empty-target"
    empty.mkdir()
    status = updater._read_target_marker(empty, "A")
    assert status.disposition is TargetSlotDisposition.EMPTY
    assert status.marker is None

    target = tmp_path / "existing-target"
    target.mkdir()
    (target / "payload").write_bytes(b"old")
    marker = SimpleNamespace(
        slot=Slot.A,
        device_udid="test-device",
        durability=None,
        verification=SimpleNamespace(level=VerificationLevel.ENCRYPTED_MANIFEST),
    )
    monkeypatch.setattr(generation, "read_marker", lambda path: marker)

    status = updater._read_target_marker(target, "A")
    assert status.disposition is TargetSlotDisposition.REBUILD_REQUIRED
    assert status.marker is marker
    assert "lacks payload-audit" in status.reason

    marker.durability = object()
    marker.verification = SimpleNamespace(level=VerificationLevel.PAYLOAD_AUDIT)
    status = updater._read_target_marker(target, "A")
    assert status.disposition is TargetSlotDisposition.VERIFIED
    assert status.marker is marker
    assert checked == [target]

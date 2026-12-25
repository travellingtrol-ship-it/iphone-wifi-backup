import fcntl
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.settings_audit import (
    SettingsAudit,
    SettingsAuditError,
    compare_settings,
    filter_settings_inventory,
)


def test_inventory_keeps_only_allowlisted_paths_and_hashes() -> None:
    entries = {
        "HomeDomain/Library/Preferences/com.example.app.plist": "a" * 64,
        "RootDomain/Library/Preferences/global.plist": "b" * 64,
        "AppDomain/com.example.app/file.dat": "c" * 64,
    }
    filtered = filter_settings_inventory(entries)
    assert len(filtered) == 2
    assert "AppDomain/com.example.app/file.dat" not in filtered


def test_inventory_rejects_path_traversal_and_invalid_hash() -> None:
    with pytest.raises(SettingsAuditError, match="path traversal"):
        filter_settings_inventory({
            "HomeDomain/Library/Preferences/../../secret": "a" * 64
        })
    with pytest.raises(SettingsAuditError, match="invalid SHA-256"):
        filter_settings_inventory({
            "HomeDomain/Library/Preferences/settings.plist": "not-a-hash"
        })


def test_compare_settings_reports_added_modified_and_removed() -> None:
    old = {
        "a": "a" * 64,
        "b": "b" * 64,
    }
    new = {
        "a": "c" * 64,
        "c": "d" * 64,
    }
    changes = compare_settings(old, new)
    assert [(item["path"], item["change"]) for item in changes] == [
        ("a", "modified"),
        ("b", "removed"),
        ("c", "added"),
    ]


def test_capture_writes_hash_only_snapshot_and_dated_log(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    first_uuid = str(uuid4())
    second_uuid = str(uuid4())
    path = "HomeDomain/Library/Preferences/com.example.settings.plist"

    assert audit.capture({path: "a" * 64}, generation_uuid=first_uuid, captured_at=now) == []
    changes = audit.capture({path: "b" * 64}, generation_uuid=second_uuid, captured_at=now)
    assert len(changes) == 1
    assert changes[0]["change"] == "modified"

    snapshot = json.loads(audit.snapshot_path.read_text())
    assert snapshot["entries"][path] == "b" * 64
    log = [json.loads(line) for line in audit.log_path.read_text().splitlines()]
    assert len(log) == 2
    assert log[1]["generation_uuid"] == second_uuid
    assert log[1]["changes"][0]["previous_sha256"] == "a" * 64
    assert "preference_value" not in audit.log_path.read_text()


def test_capture_rejects_naive_timestamp(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    with pytest.raises(SettingsAuditError, match="timezone-aware"):
        audit.capture({}, generation_uuid=str(uuid4()), captured_at=datetime(2026, 12, 16))


def test_capture_is_idempotent_for_same_generation_after_interrupted_snapshot(
    tmp_path: Path,
) -> None:
    audit = SettingsAudit(tmp_path)
    generation = str(uuid4())
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    path = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture({path: "a" * 64}, generation_uuid=generation, captured_at=now)
    audit.capture({path: "a" * 64}, generation_uuid=generation, captured_at=now)
    records = [json.loads(line) for line in audit.log_path.read_text().splitlines()]
    assert len(records) == 1


def test_interrupted_snapshot_write_is_reconciled_before_next_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.settings_audit as audit_module

    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    first, interrupted, next_generation = str(uuid4()), str(uuid4()), str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture({pref: "a" * 64}, generation_uuid=first, captured_at=now)

    real_atomic_write = audit_module.atomic_write_json

    def fail_snapshot(path: Path, value: dict, *, mode: int = 0o600) -> None:
        if Path(path) == audit.snapshot_path:
            raise OSError("simulated snapshot disk error")
        real_atomic_write(path, value, mode=mode)

    monkeypatch.setattr(audit_module, "atomic_write_json", fail_snapshot)
    with pytest.raises(SettingsAuditError, match="persist settings snapshot"):
        audit.capture({pref: "b" * 64}, generation_uuid=interrupted, captured_at=now)

    monkeypatch.setattr(audit_module, "atomic_write_json", real_atomic_write)
    changes = audit.capture({pref: "c" * 64}, generation_uuid=next_generation, captured_at=now)

    assert len(changes) == 1
    assert changes[0]["previous_sha256"] == "b" * 64
    records = [json.loads(line) for line in audit.log_path.read_text().splitlines()]
    assert records[-1]["generation_uuid"] == next_generation
    assert records[-1]["changes"][0]["previous_sha256"] == "b" * 64


def test_interrupted_partial_audit_log_tail_is_discarded_before_next_append(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    first, second = str(uuid4()), str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture({pref: "a" * 64}, generation_uuid=first, captured_at=now)
    with audit.log_path.open("ab") as stream:
        stream.write(b'{"schema_version":1,"generation_uuid":"partial')
        stream.flush()

    audit.capture({pref: "b" * 64}, generation_uuid=second, captured_at=now)

    records = [json.loads(line) for line in audit.log_path.read_text().splitlines()]
    assert [record["generation_uuid"] for record in records] == [first, second]
    assert records[-1]["changes"][0]["previous_sha256"] == "a" * 64


def test_retry_for_same_generation_rejects_changed_inventory_and_preserves_baseline(
    tmp_path: Path,
) -> None:
    audit = SettingsAudit(tmp_path)
    generation = str(uuid4())
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    pref = "HomeDomain/Library/Preferences/settings.plist"
    original = "a" * 64
    changed = "b" * 64

    audit.capture({pref: original}, generation_uuid=generation, captured_at=now)
    snapshot_before = audit.snapshot_path.read_bytes()
    log_before = audit.log_path.read_bytes()

    with pytest.raises(SettingsAuditError, match="different inventory"):
        audit.capture({pref: changed}, generation_uuid=generation, captured_at=now)

    assert audit.snapshot_path.read_bytes() == snapshot_before
    assert audit.log_path.read_bytes() == log_before
    snapshot = json.loads(audit.snapshot_path.read_text())
    assert snapshot["entries"][pref] == original


def test_capture_creates_a_new_audit_directory_before_reconciliation(tmp_path: Path) -> None:
    audit_dir = tmp_path / "state" / "settings-audit"
    audit_dir.parent.mkdir()
    audit = SettingsAudit(audit_dir)
    pref = "HomeDomain/Library/Preferences/settings.plist"

    audit.capture(
        {pref: "a" * 64},
        generation_uuid=str(uuid4()),
        captured_at=datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc),
    )

    assert audit_dir.is_dir()
    assert audit.log_path.is_file()
    assert audit.snapshot_path.is_file()


def test_reconciliation_rejects_malformed_latest_complete_record(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    generation = str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture(
        {pref: "a" * 64},
        generation_uuid=generation,
        captured_at=datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc),
    )
    record = json.loads(audit.log_path.read_text().splitlines()[-1])
    record["schema_version"] = 999
    audit.log_path.write_text(json.dumps(record) + "\n")

    with pytest.raises(SettingsAuditError, match="invalid schema"):
        audit.capture(
            {pref: "b" * 64},
            generation_uuid=str(uuid4()),
            captured_at=datetime(2026, 12, 17, 8, 5, tzinfo=timezone.utc),
        )


def test_audit_log_rotates_into_bounded_segments_without_losing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SettingsAudit, "MAX_LOG_SEGMENT_BYTES", 700)
    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    pref = "HomeDomain/Library/Preferences/settings.plist"
    first, second = str(uuid4()), str(uuid4())

    audit.capture({pref: "a" * 64}, generation_uuid=first, captured_at=now)
    audit.capture({pref: "b" * 64}, generation_uuid=second, captured_at=now)

    archives = sorted(tmp_path.glob("settings-changes-*.jsonl"))
    assert len(archives) == 1
    assert len(audit._read_log_records()) == 2
    assert audit._record_for_generation(first) is not None
    assert audit._record_for_generation(second) is not None


def test_interrupted_snapshot_write_can_retry_same_generation_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.settings_audit as audit_module

    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    first, interrupted = str(uuid4()), str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture({pref: "a" * 64}, generation_uuid=first, captured_at=now)
    real_atomic_write = audit_module.atomic_write_json

    def fail_snapshot(path: Path, value: dict, *, mode: int = 0o600) -> None:
        if Path(path) == audit.snapshot_path:
            raise OSError("simulated snapshot disk error")
        real_atomic_write(path, value, mode=mode)

    monkeypatch.setattr(audit_module, "atomic_write_json", fail_snapshot)
    with pytest.raises(SettingsAuditError, match="persist settings snapshot"):
        audit.capture({pref: "b" * 64}, generation_uuid=interrupted, captured_at=now)

    monkeypatch.setattr(audit_module, "atomic_write_json", real_atomic_write)
    retried_changes = audit.capture(
        {pref: "b" * 64}, generation_uuid=interrupted, captured_at=now
    )

    snapshot = json.loads(audit.snapshot_path.read_text())
    assert snapshot["generation_uuid"] == interrupted
    assert snapshot["entries"][pref] == "b" * 64
    records = audit._read_log_records()
    assert [record["generation_uuid"] for record in records] == [first, interrupted]
    assert retried_changes[0]["previous_sha256"] == "a" * 64


def test_incomplete_audit_record_preserves_last_good_snapshot_and_is_idempotent(
    tmp_path: Path
) -> None:
    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    first, second = str(uuid4()), str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture({pref: "a" * 64}, generation_uuid=first, captured_at=now)
    snapshot_before = audit.snapshot_path.read_bytes()

    audit.capture_failure(
        generation_uuid=second,
        slot="A",
        captured_at=now + timedelta(days=1),
        error_type="SettingsInventoryError",
    )
    audit.capture_failure(
        generation_uuid=second,
        slot="A",
        captured_at=now + timedelta(days=1),
        error_type="SettingsInventoryError",
    )

    assert audit.snapshot_path.read_bytes() == snapshot_before
    records = audit._read_log_records()
    assert len(records) == 2
    assert records[-1]["status"] == "incomplete"
    assert records[-1]["error_type"] == "SettingsInventoryError"
    assert audit.capture(
        {pref: "b" * 64},
        generation_uuid=second,
        captured_at=now + timedelta(days=1),
    ) == []
    assert audit.snapshot_path.read_bytes() == snapshot_before



def test_retry_resynchronizes_existing_log_record_before_marking_audit_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.settings_audit as audit_module

    audit = SettingsAudit(tmp_path)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    first, interrupted = str(uuid4()), str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    audit.capture({pref: "a" * 64}, generation_uuid=first, captured_at=now)

    log_info = audit.log_path.stat()
    real_fsync = audit_module.os.fsync
    failed = False

    def fail_append_file_sync(fd: int) -> None:
        nonlocal failed
        info = os.fstat(fd)
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        if (
            not failed
            and (info.st_dev, info.st_ino) == (log_info.st_dev, log_info.st_ino)
            and (flags & os.O_ACCMODE) == os.O_WRONLY
        ):
            failed = True
            raise OSError("simulated audit append fsync failure")
        real_fsync(fd)

    import os
    monkeypatch.setattr(audit_module.os, "fsync", fail_append_file_sync)
    with pytest.raises(SettingsAuditError, match="cannot append settings audit log"):
        audit.capture({pref: "b" * 64}, generation_uuid=interrupted, captured_at=now)
    assert failed

    monkeypatch.setattr(audit_module.os, "fsync", real_fsync)
    log_info = audit.log_path.stat()
    directory_info = audit.state_directory.stat()
    synced_log = False
    synced_directory = False

    def record_retry_barriers(fd: int) -> None:
        nonlocal synced_log, synced_directory
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == (log_info.st_dev, log_info.st_ino):
            synced_log = True
        if (info.st_dev, info.st_ino) == (directory_info.st_dev, directory_info.st_ino):
            synced_directory = True
        real_fsync(fd)

    monkeypatch.setattr(audit_module.os, "fsync", record_retry_barriers)
    changes = audit.capture({pref: "b" * 64}, generation_uuid=interrupted, captured_at=now)

    assert synced_log
    assert synced_directory
    assert changes[0]["previous_sha256"] == "a" * 64
    records = audit._read_log_records()
    assert [record["generation_uuid"] for record in records] == [first, interrupted]


def test_oversized_snapshot_is_recorded_incomplete_and_future_capture_continues(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    oversized = {
        f"HomeDomain/Library/Preferences/{index:06d}-{'x' * 110}.plist": "a" * 64
        for index in range(90000)
    }
    oversized_generation = str(uuid4())
    assert audit.capture(oversized, generation_uuid=oversized_generation) == []
    incomplete = audit.record_for_generation(oversized_generation)
    assert incomplete is not None
    assert incomplete["status"] == "incomplete"
    assert "8 MiB" in incomplete["failure_reason"]
    assert not audit.snapshot_path.exists()

    small_generation = str(uuid4())
    pref = "HomeDomain/Library/Preferences/settings.plist"
    assert audit.capture({pref: "b" * 64}, generation_uuid=small_generation) == []
    assert json.loads(audit.snapshot_path.read_text())["entries"][pref] == "b" * 64


def test_incomplete_record_schema_is_checked_by_all_idempotent_entry_points(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    generation = str(uuid4())
    audit._ensure_state_directory()
    audit._append_log({
        "schema_version": 1,
        "status": "incomplete",
        "generation_uuid": generation,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    })

    with pytest.raises(SettingsAuditError, match="incomplete settings audit record"):
        audit.record_for_generation(generation)
    with pytest.raises(SettingsAuditError, match="incomplete settings audit record"):
        audit.capture_failure(
            generation_uuid=generation,
            slot="A",
            captured_at=datetime.now(timezone.utc),
            error_type="InventoryError",
        )
    with pytest.raises(SettingsAuditError, match="incomplete settings audit record"):
        audit.capture(
            {"HomeDomain/Library/Preferences/settings.plist": "a" * 64},
            generation_uuid=generation,
        )


def test_audit_directory_fsync_failure_is_classified_as_settings_audit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import iphone_backup.settings_audit as audit_module

    audit = SettingsAudit(tmp_path / "settings-audit")
    generation = str(uuid4())
    audit.capture({}, generation_uuid=generation)
    directory_info = audit.state_directory.stat()
    real_fsync = audit_module.os.fsync

    def fail_directory_sync(fd: int) -> None:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == (directory_info.st_dev, directory_info.st_ino):
            raise OSError("simulated log directory fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(audit_module.os, "fsync", fail_directory_sync)
    with pytest.raises(SettingsAuditError, match="sync settings audit directory"):
        audit.record_for_generation(generation)



def test_audit_lookup_scans_only_latest_three_archives(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    for number in range(1, 5):
        path = tmp_path / f"settings-changes-{number:08d}.jsonl"
        path.write_text("malformed oldest archive" if number == 1 else "")
    assert audit._read_log_records() == []


def test_audit_rotation_retains_at_most_twelve_archives(tmp_path: Path) -> None:
    audit = SettingsAudit(tmp_path)
    audit.MAX_LOG_SEGMENT_BYTES = 1024
    for number in range(1, 15):
        (tmp_path / f"settings-changes-{number:08d}.jsonl").write_text("{}\n")
    audit.log_path.write_text("x" * audit.MAX_LOG_SEGMENT_BYTES)
    audit._append_log({"schema_version": 1, "generation_uuid": str(uuid4()), "changes": []})
    archives = sorted(tmp_path.glob("settings-changes-*.jsonl"))
    assert len(archives) == 12

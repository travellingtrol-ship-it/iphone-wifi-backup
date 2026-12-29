from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from iphone_backup.models import (
    DurabilityEvidence,
    ModelError,
    PersistentState,
    PendingSettingsAudit,
    RecoveryReason,
    SchedulerState,
    Slot,
    TransactionPhase,
    TransactionRecord,
    VerificationEvidence,
    WriterState,
    VerificationLevel,
)


def sample_state() -> PersistentState:
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    tx = TransactionRecord(
        transaction_id=str(uuid4()),
        slot=Slot.A,
        phase=TransactionPhase.CANDIDATE_READY,
        candidate_path="/mnt/backup/.staging/tx-1",
        active_path="/mnt/backup/Backup-A",
        rollback_path="/mnt/backup/.rollback/tx-1",
        rejected_path="/mnt/backup/.rejected/tx-1",
        quarantine_path="/mnt/backup/.quarantine/tx-1",
        candidate_uuid=str(uuid4()),
        device_udid="test-device",
        full_backup=True,
        previous_uuid=str(uuid4()),
        created_at=now,
        durability=DurabilityEvidence(
            method="fsync-files-and-directories+syncfs",
            filesystem_type="ext4",
            regular_files=121,
            completed_at=now,
        ),
        verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=now,
            file_count=120,
            manifest_ok=True,
        ),
    )
    return PersistentState(
        revision=7,
        scheduler=SchedulerState(last_success_at=now, pending_slot=Slot.B),
        transaction=tx,
        last_storage_alert_at=now,
        pending_settings_audit=PendingSettingsAudit(
            generation_uuid=str(uuid4()),
            active_path="/mnt/backup/Backup-A/device-1",
            device_udid="test-device",
            captured_at=now,
        ),
    )


def test_state_round_trip_preserves_transaction_and_scheduler() -> None:
    original = sample_state()
    restored = PersistentState.from_dict(original.to_dict())
    assert restored == original
    assert restored.revision == 7
    assert restored.transaction is not None
    assert restored.transaction.phase is TransactionPhase.CANDIDATE_READY
    assert restored.transaction.durability is not None
    assert restored.transaction.durability.filesystem_type == "ext4"
    assert restored.scheduler.pending_slot is Slot.B


def test_state_serializes_three_distinct_ownership_records() -> None:
    state = sample_state()
    data = state.to_dict()
    assert set(data) == {"schema_version", "revision", "scheduler_record", "journal_record", "alert_record"}
    assert set(data["scheduler_record"]) == {"scheduler"}
    assert set(data["journal_record"]) == {"transaction", "pending_settings_audit"}
    assert set(data["alert_record"]) == {
        "last_storage_alert_at", "last_full_backup_alert_at", "last_fallback_warning"
    }
    restored = PersistentState.from_dict(data)
    assert restored == state
    assert restored.scheduler_record == state.scheduler_record
    assert restored.journal_record == state.journal_record
    assert restored.alert_record == state.alert_record


def test_flat_schema_one_state_remains_readable_for_safe_upgrade() -> None:
    state = sample_state()
    now = state.scheduler.last_success_at
    assert now is not None
    legacy = {
        "schema_version": 1,
        "revision": state.revision,
        "scheduler": state.scheduler.to_dict(),
        "transaction": state.transaction.to_dict() if state.transaction else None,
        "last_storage_alert_at": state.last_storage_alert_at.isoformat() if state.last_storage_alert_at else None,
        "last_full_backup_alert_at": state.last_full_backup_alert_at.isoformat() if state.last_full_backup_alert_at else None,
        "pending_settings_audit": state.pending_settings_audit.to_dict() if state.pending_settings_audit else None,
        "last_fallback_warning": state.last_fallback_warning,
    }
    assert PersistentState.from_dict(legacy) == state


def test_future_schema_version_fails_closed() -> None:
    data = sample_state().to_dict()
    data["schema_version"] = 999
    with pytest.raises(ModelError, match="unsupported state schema"):
        PersistentState.from_dict(data)


def test_unknown_state_field_fails_closed() -> None:
    data = sample_state().to_dict()
    data["mystery_flag"] = True
    with pytest.raises(ModelError, match="unknown state fields"):
        PersistentState.from_dict(data)


def test_naive_timestamp_is_rejected() -> None:
    data = sample_state().to_dict()
    data["scheduler_record"]["scheduler"]["last_success_at"] = "2026-12-16T20:00:00"
    with pytest.raises(ModelError, match="must include a timezone"):
        PersistentState.from_dict(data)


def test_none_verification_cannot_claim_manifest_success() -> None:
    with pytest.raises(ModelError, match="NONE verification"):
        VerificationEvidence(manifest_ok=True)


def test_transaction_path_must_be_absolute() -> None:
    with pytest.raises(ModelError, match="all transaction paths must be absolute"):
        TransactionRecord(
            transaction_id=str(uuid4()),
            slot=Slot.A,
            phase=TransactionPhase.PREPARING,
            candidate_path="relative/candidate",
            active_path="/mnt/backup/Backup-A",
            rollback_path="/mnt/backup/.rollback/tx",
            rejected_path="/mnt/backup/.rejected/tx",
            quarantine_path="/mnt/backup/.quarantine/tx",
            candidate_uuid=str(uuid4()),
            device_udid="test-device",
            full_backup=True,
        )


def test_missing_transaction_timestamp_is_rejected_as_model_error() -> None:
    data = sample_state().to_dict()
    data["journal_record"]["transaction"]["created_at"] = None
    with pytest.raises(ModelError, match="created_at must be a timezone-aware datetime"):
        PersistentState.from_dict(data)


def test_boolean_schema_version_is_not_accepted_as_integer_one() -> None:
    data = sample_state().to_dict()
    data["schema_version"] = True
    with pytest.raises(ModelError, match="unsupported state schema"):
        PersistentState.from_dict(data)


def test_boolean_revision_is_rejected() -> None:
    data = sample_state().to_dict()
    data["revision"] = True
    with pytest.raises(ModelError, match="revision must be an integer"):
        PersistentState.from_dict(data)


def test_transaction_roundtrip_preserves_writer_process_group_identity() -> None:
    transaction = sample_state().transaction
    assert transaction is not None
    transaction = replace(
        transaction,
        phase=TransactionPhase.PREPARING,
        writer_state=WriterState.RUNNING,
        writer_pgid=43210,
    )
    restored = TransactionRecord.from_dict(transaction.to_dict())
    assert restored.writer_state is WriterState.RUNNING
    assert restored.writer_pgid == 43210


def test_running_writer_requires_process_group_identity() -> None:
    transaction = sample_state().transaction
    assert transaction is not None
    with pytest.raises(ModelError, match="persisted process-group ID"):
        replace(transaction, writer_state=WriterState.RUNNING)


def test_transaction_round_trips_writer_boot_identity_and_accepts_legacy_missing_field() -> None:
    transaction = TransactionRecord(
        transaction_id="11111111-2222-4333-8444-555555555555",
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path="/mnt/backup/.staging/tx/device",
        active_path="/mnt/backup/Backup-A/device",
        rollback_path="/mnt/backup/.rollback/tx/device",
        rejected_path="/mnt/backup/.rejected/tx/device",
        quarantine_path="/mnt/backup/.quarantine/tx/device",
        candidate_uuid="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        device_udid="device",
        full_backup=True,
        writer_state=WriterState.RUNNING,
        writer_pgid=12345,
        writer_boot_id="99999999-8888-4777-8666-555555555555",
    )
    serialized = transaction.to_dict()
    assert TransactionRecord.from_dict(serialized).writer_boot_id == transaction.writer_boot_id
    serialized.pop("writer_boot_id")
    assert TransactionRecord.from_dict(serialized).writer_boot_id is None


def test_physical_restore_requires_explicit_payload_audit_evidence() -> None:
    now = datetime.now(timezone.utc)
    with pytest.raises(ModelError, match="requires explicit successful PAYLOAD_AUDIT"):
        VerificationEvidence(
            level=VerificationLevel.PHYSICAL_RESTORE,
            verified_at=now,
            file_count=1,
            manifest_ok=True,
        )
    evidence = VerificationEvidence(
        level=VerificationLevel.PHYSICAL_RESTORE,
        verified_at=now,
        file_count=1,
        manifest_ok=True,
        payload_audit_ok=True,
    )
    assert VerificationEvidence.from_dict(evidence.to_dict()) == evidence



def test_fixed_quarterly_anchor_and_recovery_reason_round_trip() -> None:
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    state = replace(
        sample_state(),
        scheduler=SchedulerState(last_success_at=now, full_a_anchor_at=now),
        transaction=replace(
            sample_state().transaction,
            recovery_reason=RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS,
            recovery_note="target predecessor is WIP",
        ),
    )
    restored = PersistentState.from_dict(state.to_dict())
    assert restored.scheduler.full_a_anchor_at == now
    assert restored.transaction is not None
    assert restored.transaction.recovery_reason is RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS


def test_in_place_candidate_path_may_equal_active_path() -> None:
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    transaction = TransactionRecord(
        transaction_id=str(uuid4()),
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path="/mnt/backup/Backup-A/device-1",
        active_path="/mnt/backup/Backup-A/device-1",
        rollback_path="/mnt/backup/.rollback/tx/device-1",
        rejected_path="/mnt/backup/.rejected/tx/device-1",
        quarantine_path="/mnt/backup/.quarantine/tx/device-1",
        candidate_uuid=str(uuid4()),
        device_udid="test-device",
        full_backup=True,
        created_at=now,
    )
    assert transaction.candidate_path == transaction.active_path

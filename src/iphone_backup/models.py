"""Typed, versioned domain records for the clean backup implementation.

These models describe persisted state; they do not perform filesystem mutations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import UUID


STATE_SCHEMA_VERSION = 2


class ModelError(ValueError):
    """Persisted or constructed domain data violates the schema."""


class Slot(StrEnum):
    A = "A"
    B = "B"


class VerificationLevel(StrEnum):
    NONE = "none"
    METADATA = "metadata"
    ENCRYPTED_MANIFEST = "encrypted_manifest"
    PAYLOAD_AUDIT = "payload_audit"
    PHYSICAL_RESTORE = "physical_restore"


class TransactionPhase(StrEnum):
    PREPARING = "PREPARING"
    CANDIDATE_READY = "CANDIDATE_READY"
    SWAP_INTENT = "SWAP_INTENT"
    # Legacy staged-transaction compatibility only. New in-place transactions
    # never park or roll back the target predecessor.
    OLD_PARKED = "OLD_PARKED"
    NEW_INSTALLED = "NEW_INSTALLED"
    INSTALLED_VERIFIED = "INSTALLED_VERIFIED"
    COMMITTED = "COMMITTED"
    RETIRE_INTENT = "RETIRE_INTENT"
    RETIRING = "RETIRING"
    DONE = "DONE"
    # Legacy recovery states retained for journal compatibility and the
    # existing staged-transaction regression tests; not emitted in-place.
    ROLLBACK_INTENT = "ROLLBACK_INTENT"
    CANDIDATE_REJECT_INTENT = "CANDIDATE_REJECT_INTENT"
    CANDIDATE_REJECTED = "CANDIDATE_REJECTED"
    PREVIOUS_RESTORE_INTENT = "PREVIOUS_RESTORE_INTENT"
    PREVIOUS_RESTORED = "PREVIOUS_RESTORED"
    ROLLED_BACK = "ROLLED_BACK"
    NEEDS_OPERATOR = "NEEDS_OPERATOR"


class WriterState(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"


class RecoveryReason(StrEnum):
    NONE = "none"
    FALLBACK_ATTENTION = "fallback_attention"
    ABANDONMENT_IN_PROGRESS = "abandonment_in_progress"
    RECEIPT_MISSING_SWAP = "receipt_missing_swap"
    TARGET_PREDECESSOR_WORK_IN_PROGRESS = "target_predecessor_work_in_progress"
    IN_PLACE_VERIFICATION_FAILED = "in_place_verification_failed"


def _aware_datetime(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ModelError(f"{field_name} must be an ISO-8601 string or null")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ModelError(f"{field_name} is not valid ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ModelError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _uuid(value: Any, field_name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise ModelError(f"{field_name} must be a UUID string")
    try:
        return str(UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ModelError(f"{field_name} must be a valid UUID") from exc


@dataclass(frozen=True)
class VerificationEvidence:
    level: VerificationLevel = VerificationLevel.NONE
    verified_at: datetime | None = None
    file_count: int | None = None
    manifest_ok: bool = False
    details: str = ""
    payload_audit_ok: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.level, VerificationLevel):
            raise ModelError("level must be a VerificationLevel")
        if self.verified_at is not None and (
            not isinstance(self.verified_at, datetime) or self.verified_at.tzinfo is None or self.verified_at.utcoffset() is None
        ):
            raise ModelError("verified_at must be timezone-aware")
        if not isinstance(self.manifest_ok, bool) or not isinstance(self.details, str) or not isinstance(self.payload_audit_ok, bool):
            raise ModelError("manifest_ok and payload_audit_ok must be boolean and details must be text")
        if self.file_count is not None and (
            not isinstance(self.file_count, int) or isinstance(self.file_count, bool) or self.file_count < 0
        ):
            raise ModelError("file_count must be a non-negative integer")
        if self.level is VerificationLevel.NONE and (self.manifest_ok or self.file_count is not None):
            raise ModelError("NONE verification cannot contain successful verification evidence")
        if self.manifest_ok and self.level not in (
            VerificationLevel.ENCRYPTED_MANIFEST,
            VerificationLevel.PAYLOAD_AUDIT,
            VerificationLevel.PHYSICAL_RESTORE,
        ):
            raise ModelError("manifest_ok requires encrypted-manifest verification or stronger")
        if self.manifest_ok and self.verified_at is None:
            raise ModelError("successful verification requires a timestamp")
        if self.level in (VerificationLevel.PAYLOAD_AUDIT, VerificationLevel.PHYSICAL_RESTORE) and not self.manifest_ok:
            raise ModelError("higher verification levels require manifest verification")
        if self.level is VerificationLevel.PHYSICAL_RESTORE and not self.payload_audit_ok:
            raise ModelError("PHYSICAL_RESTORE requires explicit successful PAYLOAD_AUDIT evidence")
        if self.payload_audit_ok and self.level not in (VerificationLevel.PAYLOAD_AUDIT, VerificationLevel.PHYSICAL_RESTORE):
            raise ModelError("payload_audit_ok requires PAYLOAD_AUDIT or PHYSICAL_RESTORE level")

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level.value,
            "verified_at": self.verified_at.astimezone(timezone.utc).isoformat() if self.verified_at else None,
            "file_count": self.file_count,
            "manifest_ok": self.manifest_ok,
            "details": self.details,
            "payload_audit_ok": self.payload_audit_ok,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VerificationEvidence":
        _keys(data, {"level", "verified_at", "file_count", "manifest_ok", "details", "payload_audit_ok"}, "verification")
        try:
            level = VerificationLevel(data["level"])
        except (KeyError, ValueError) as exc:
            raise ModelError("invalid verification level") from exc
        count = data.get("file_count")
        if count is not None and (not isinstance(count, int) or isinstance(count, bool)):
            raise ModelError("file_count must be an integer or null")
        if not isinstance(data.get("manifest_ok", False), bool):
            raise ModelError("manifest_ok must be boolean")
        details = data.get("details", "")
        if not isinstance(details, str):
            raise ModelError("verification details must be text")
        payload_audit_ok = data.get("payload_audit_ok", False)
        if not isinstance(payload_audit_ok, bool):
            raise ModelError("payload_audit_ok must be boolean")
        return cls(level, _aware_datetime(data.get("verified_at"), "verified_at"),
                   count, data.get("manifest_ok", False), details, payload_audit_ok)



@dataclass(frozen=True)
class DurabilityEvidence:
    method: str
    filesystem_type: str
    regular_files: int
    completed_at: datetime

    def __post_init__(self) -> None:
        if not self.method or not self.filesystem_type:
            raise ModelError("durability method and filesystem type are required")
        if not isinstance(self.regular_files, int) or isinstance(self.regular_files, bool) or self.regular_files < 0:
            raise ModelError("durability regular_files must be a non-negative integer")
        if not isinstance(self.completed_at, datetime) or self.completed_at.tzinfo is None or self.completed_at.utcoffset() is None:
            raise ModelError("durability completed_at must be timezone-aware")

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "filesystem_type": self.filesystem_type,
            "regular_files": self.regular_files,
            "completed_at": self.completed_at.astimezone(timezone.utc).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DurabilityEvidence":
        _keys(data, {"method", "filesystem_type", "regular_files", "completed_at"}, "durability")
        count = data.get("regular_files")
        if not isinstance(count, int) or isinstance(count, bool):
            raise ModelError("durability regular_files must be an integer")
        method = data.get("method")
        fs_type = data.get("filesystem_type")
        if not isinstance(method, str) or not isinstance(fs_type, str):
            raise ModelError("durability method and filesystem type must be text")
        return cls(method, fs_type, count, _aware_datetime(data.get("completed_at"), "durability.completed_at"))


@dataclass(frozen=True)
class TransactionRecord:
    transaction_id: str
    slot: Slot
    phase: TransactionPhase
    candidate_path: str
    active_path: str
    rollback_path: str
    rejected_path: str
    quarantine_path: str
    candidate_uuid: str
    device_udid: str
    full_backup: bool
    previous_uuid: str | None = None
    recovery_note: str | None = None
    recovery_reason: RecoveryReason = RecoveryReason.NONE
    operator_resume_phase: TransactionPhase | None = None
    writer_state: WriterState = WriterState.NOT_STARTED
    writer_pgid: int | None = None
    writer_boot_id: str | None = None
    durability: DurabilityEvidence | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    verification: VerificationEvidence = field(default_factory=VerificationEvidence)

    def __post_init__(self) -> None:
        if not isinstance(self.slot, Slot) or not isinstance(self.phase, TransactionPhase):
            raise ModelError("slot and phase must use their declared enums")
        if not isinstance(self.verification, VerificationEvidence):
            raise ModelError("verification must be VerificationEvidence")
        if self.durability is not None and not isinstance(self.durability, DurabilityEvidence):
            raise ModelError("durability must be DurabilityEvidence or null")
        _uuid(self.transaction_id, "transaction_id")
        _uuid(self.candidate_uuid, "candidate_uuid")
        _uuid(self.previous_uuid, "previous_uuid", optional=True)
        if not isinstance(self.device_udid, str) or not self.device_udid.strip():
            raise ModelError("device_udid is required")
        if not isinstance(self.full_backup, bool):
            raise ModelError("full_backup must be boolean")
        if not self.full_backup and self.previous_uuid is None:
            raise ModelError("incremental transactions require a previous generation UUID")
        if self.recovery_note is not None and not isinstance(self.recovery_note, str):
            raise ModelError("recovery_note must be text or null")
        if not isinstance(self.recovery_reason, RecoveryReason):
            raise ModelError("recovery_reason must be a RecoveryReason")
        if self.operator_resume_phase is not None and not isinstance(self.operator_resume_phase, TransactionPhase):
            raise ModelError("operator_resume_phase must be a TransactionPhase or null")
        if self.operator_resume_phase is not None and self.phase is not TransactionPhase.NEEDS_OPERATOR:
            raise ModelError("operator_resume_phase is valid only for NEEDS_OPERATOR transactions")
        if not isinstance(self.writer_state, WriterState):
            raise ModelError("writer_state must be a WriterState")
        if self.writer_pgid is not None and (
            isinstance(self.writer_pgid, bool) or not isinstance(self.writer_pgid, int) or self.writer_pgid <= 0
        ):
            raise ModelError("writer_pgid must be a positive integer or null")
        if self.writer_state is WriterState.RUNNING and self.writer_pgid is None:
            raise ModelError("a running writer must have a persisted process-group ID")
        _uuid(self.writer_boot_id, "writer_boot_id", optional=True)
        if self.writer_state in (WriterState.NOT_STARTED, WriterState.STARTING) and self.writer_pgid is not None:
            raise ModelError("a writer process-group ID is valid only after process startup")
        paths = (self.candidate_path, self.active_path, self.rollback_path,
                 self.rejected_path, self.quarantine_path)
        if any(not isinstance(path, str) or not path.startswith("/") for path in paths):
            raise ModelError("all transaction paths must be absolute paths")
        if self.candidate_path != self.active_path and len(set(paths)) != len(paths):
            raise ModelError("transaction paths must be distinct except for the in-place candidate/active path")
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ModelError("created_at must be a timezone-aware datetime")

    def to_dict(self) -> dict[str, Any]:
        return {
            "transaction_id": str(UUID(self.transaction_id)),
            "slot": self.slot.value,
            "phase": self.phase.value,
            "candidate_path": self.candidate_path,
            "active_path": self.active_path,
            "rollback_path": self.rollback_path,
            "rejected_path": self.rejected_path,
            "quarantine_path": self.quarantine_path,
            "candidate_uuid": str(UUID(self.candidate_uuid)),
            "device_udid": self.device_udid,
            "full_backup": self.full_backup,
            "previous_uuid": str(UUID(self.previous_uuid)) if self.previous_uuid else None,
            "recovery_note": self.recovery_note,
            "recovery_reason": self.recovery_reason.value,
            "operator_resume_phase": self.operator_resume_phase.value if self.operator_resume_phase else None,
            "writer_state": self.writer_state.value,
            "writer_pgid": self.writer_pgid,
            "writer_boot_id": self.writer_boot_id,
            "durability": self.durability.to_dict() if self.durability else None,
            "created_at": self.created_at.astimezone(timezone.utc).isoformat(),
            "verification": self.verification.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TransactionRecord":
        _keys(data, {"transaction_id", "slot", "phase", "candidate_path", "active_path",
                     "rollback_path", "rejected_path", "quarantine_path", "candidate_uuid",
                     "device_udid", "full_backup", "previous_uuid", "recovery_note",
                     "recovery_reason", "operator_resume_phase", "writer_state", "writer_pgid", "writer_boot_id",
                     "durability", "created_at", "verification"}, "transaction")
        try:
            return cls(
                transaction_id=data["transaction_id"],
                slot=Slot(data["slot"]),
                phase=TransactionPhase(data["phase"]),
                candidate_path=data["candidate_path"],
                active_path=data["active_path"],
                rollback_path=data["rollback_path"],
                rejected_path=data["rejected_path"],
                quarantine_path=data["quarantine_path"],
                candidate_uuid=data["candidate_uuid"],
                device_udid=data["device_udid"],
                full_backup=data["full_backup"],
                previous_uuid=data.get("previous_uuid"),
                recovery_note=data.get("recovery_note"),
                recovery_reason=RecoveryReason(data.get("recovery_reason", RecoveryReason.NONE.value)),
                operator_resume_phase=(
                    TransactionPhase(data["operator_resume_phase"])
                    if data.get("operator_resume_phase") is not None else None
                ),
                writer_state=WriterState(data.get("writer_state", WriterState.NOT_STARTED.value)),
                writer_pgid=data.get("writer_pgid"),
                writer_boot_id=data.get("writer_boot_id"),
                durability=DurabilityEvidence.from_dict(data["durability"]) if data.get("durability") is not None else None,
                created_at=_aware_datetime(data["created_at"], "created_at"),  # type: ignore[arg-type]
                verification=VerificationEvidence.from_dict(data.get("verification", {})),
            )
        except (KeyError, ValueError, TypeError) as exc:
            if isinstance(exc, ModelError):
                raise
            raise ModelError(f"invalid transaction record: {exc}") from exc


@dataclass(frozen=True)
class SchedulerState:
    last_success_at: datetime | None = None
    last_full_a_at: datetime | None = None
    last_full_b_at: datetime | None = None
    last_slot: Slot = Slot.B
    pending_slot: Slot | None = None
    attempt_started_at: datetime | None = None
    attempt_deadline_warned_at: datetime | None = None
    full_prewarned_stages: tuple[str, ...] = ()
    bootstrap_completed_at: datetime | None = None
    last_attempt_failure_reason: str | None = None
    attempt_failure_count: int = 0
    attempt_next_retry_at: datetime | None = None
    full_a_anchor_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.last_slot, Slot):
            raise ModelError("last_slot must be a Slot")
        if self.pending_slot is not None and not isinstance(self.pending_slot, Slot):
            raise ModelError("pending_slot must be a Slot or null")
        for name in ("last_success_at", "last_full_a_at", "last_full_b_at", "attempt_started_at", "attempt_deadline_warned_at", "bootstrap_completed_at", "attempt_next_retry_at", "full_a_anchor_at"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
            ):
                raise ModelError(f"{name} must be timezone-aware")
        if self.last_success_at is not None:
            for name in ("last_full_a_at", "last_full_b_at"):
                value = getattr(self, name)
                if value is not None and value > self.last_success_at:
                    raise ModelError(f"{name} cannot be later than last_success_at")
        if not isinstance(self.full_prewarned_stages, tuple) or any(x not in {"6h", "3h", "15m"} for x in self.full_prewarned_stages):
            raise ModelError("full_prewarned_stages must contain only 6h, 3h or 15m")
        if self.last_attempt_failure_reason is not None and not isinstance(self.last_attempt_failure_reason, str):
            raise ModelError("last_attempt_failure_reason must be text or null")
        if not isinstance(self.attempt_failure_count, int) or isinstance(self.attempt_failure_count, bool) or self.attempt_failure_count < 0:
            raise ModelError("attempt_failure_count must be a non-negative integer")

    def to_dict(self) -> dict[str, Any]:
        def iso(value: datetime | None) -> str | None:
            return value.astimezone(timezone.utc).isoformat() if value else None
        return {
            "last_success_at": iso(self.last_success_at),
            "last_full_a_at": iso(self.last_full_a_at),
            "last_full_b_at": iso(self.last_full_b_at),
            "last_slot": self.last_slot.value,
            "pending_slot": self.pending_slot.value if self.pending_slot else None,
            "attempt_started_at": iso(self.attempt_started_at),
            "attempt_deadline_warned_at": iso(self.attempt_deadline_warned_at),
            "full_prewarned_stages": list(self.full_prewarned_stages),
            "bootstrap_completed_at": iso(self.bootstrap_completed_at),
            "last_attempt_failure_reason": self.last_attempt_failure_reason,
            "attempt_failure_count": self.attempt_failure_count,
            "attempt_next_retry_at": iso(self.attempt_next_retry_at),
            "full_a_anchor_at": iso(self.full_a_anchor_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SchedulerState":
        _keys(data, {"last_success_at", "last_full_a_at", "last_full_b_at", "last_slot", "pending_slot", "attempt_started_at", "attempt_deadline_warned_at", "full_prewarned_stages", "bootstrap_completed_at", "last_attempt_failure_reason", "attempt_failure_count", "attempt_next_retry_at", "full_a_anchor_at"}, "scheduler")
        try:
            last_slot = Slot(data.get("last_slot", "B"))
            pending = Slot(data["pending_slot"]) if data.get("pending_slot") else None
        except ValueError as exc:
            raise ModelError("invalid scheduler slot") from exc
        stages = data.get("full_prewarned_stages", [])
        if not isinstance(stages, list) or any(not isinstance(x, str) for x in stages):
            raise ModelError("full_prewarned_stages must be a list of strings")
        reason = data.get("last_attempt_failure_reason")
        count = data.get("attempt_failure_count", 0)
        if reason is not None and not isinstance(reason, str):
            raise ModelError("last_attempt_failure_reason must be text or null")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ModelError("attempt_failure_count must be a non-negative integer")
        return cls(
            _aware_datetime(data.get("last_success_at"), "last_success_at"),
            _aware_datetime(data.get("last_full_a_at"), "last_full_a_at"),
            _aware_datetime(data.get("last_full_b_at"), "last_full_b_at"),
            last_slot, pending,
            _aware_datetime(data.get("attempt_started_at"), "attempt_started_at"),
            _aware_datetime(data.get("attempt_deadline_warned_at"), "attempt_deadline_warned_at"),
            tuple(stages),
            _aware_datetime(data.get("bootstrap_completed_at"), "bootstrap_completed_at"),
            reason, count,
            _aware_datetime(data.get("attempt_next_retry_at"), "attempt_next_retry_at"),
            _aware_datetime(data.get("full_a_anchor_at"), "full_a_anchor_at"),
        )




@dataclass(frozen=True)
class PendingSettingsAudit:
    generation_uuid: str
    active_path: str
    device_udid: str
    captured_at: datetime

    def __post_init__(self) -> None:
        _uuid(self.generation_uuid, "pending_settings_audit.generation_uuid")
        if not isinstance(self.active_path, str) or not self.active_path.startswith("/"):
            raise ModelError("pending settings audit path must be absolute")
        if not isinstance(self.device_udid, str) or not self.device_udid.strip():
            raise ModelError("pending settings audit device_udid is required")
        if not isinstance(self.captured_at, datetime) or self.captured_at.tzinfo is None or self.captured_at.utcoffset() is None:
            raise ModelError("pending settings audit timestamp must be timezone-aware")

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_uuid": str(UUID(self.generation_uuid)),
            "active_path": self.active_path,
            "device_udid": self.device_udid,
            "captured_at": self.captured_at.astimezone(timezone.utc).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingSettingsAudit":
        _keys(data, {"generation_uuid", "active_path", "device_udid", "captured_at"}, "pending_settings_audit")
        return cls(
            generation_uuid=data["generation_uuid"],
            active_path=data["active_path"],
            device_udid=data["device_udid"],
            captured_at=_aware_datetime(data["captured_at"], "pending_settings_audit.captured_at"),
        )

@dataclass(frozen=True)
class SchedulerRecord:
    """Scheduler-owned state, independently represented within the state document."""
    scheduler: SchedulerState = field(default_factory=SchedulerState)

    def __post_init__(self) -> None:
        if not isinstance(self.scheduler, SchedulerState):
            raise ModelError("scheduler record must contain SchedulerState")

    def to_dict(self) -> dict[str, Any]:
        return {"scheduler": self.scheduler.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SchedulerRecord":
        _keys(data, {"scheduler"}, "scheduler record")
        value = data.get("scheduler", {})
        if not isinstance(value, dict):
            raise ModelError("scheduler record scheduler must be an object")
        return cls(SchedulerState.from_dict(value))


@dataclass(frozen=True)
class JournalRecord:
    """Transaction/recovery journal and slot-owned pending settings audit."""
    transaction: TransactionRecord | None = None
    pending_settings_audit: PendingSettingsAudit | None = None

    def __post_init__(self) -> None:
        if self.transaction is not None and not isinstance(self.transaction, TransactionRecord):
            raise ModelError("journal transaction must be TransactionRecord or null")
        if self.pending_settings_audit is not None and not isinstance(self.pending_settings_audit, PendingSettingsAudit):
            raise ModelError("journal pending_settings_audit must be PendingSettingsAudit or null")

    def to_dict(self) -> dict[str, Any]:
        return {
            "transaction": self.transaction.to_dict() if self.transaction else None,
            "pending_settings_audit": self.pending_settings_audit.to_dict() if self.pending_settings_audit else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JournalRecord":
        _keys(data, {"transaction", "pending_settings_audit"}, "journal record")
        tx = data.get("transaction")
        audit = data.get("pending_settings_audit")
        if tx is not None and not isinstance(tx, dict):
            raise ModelError("journal transaction must be an object or null")
        if audit is not None and not isinstance(audit, dict):
            raise ModelError("journal pending_settings_audit must be an object or null")
        return cls(
            TransactionRecord.from_dict(tx) if tx is not None else None,
            PendingSettingsAudit.from_dict(audit) if audit is not None else None,
        )


@dataclass(frozen=True)
class AlertRecord:
    """Global alert throttle and fallback-warning bookkeeping."""
    last_storage_alert_at: datetime | None = None
    last_full_backup_alert_at: datetime | None = None
    last_fallback_warning: str | None = None

    def __post_init__(self) -> None:
        for name in ("last_storage_alert_at", "last_full_backup_alert_at"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
            ):
                raise ModelError(f"{name} must be timezone-aware")
        if self.last_fallback_warning is not None and not isinstance(self.last_fallback_warning, str):
            raise ModelError("last_fallback_warning must be a string or null")

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_storage_alert_at": self.last_storage_alert_at.astimezone(timezone.utc).isoformat() if self.last_storage_alert_at else None,
            "last_full_backup_alert_at": self.last_full_backup_alert_at.astimezone(timezone.utc).isoformat() if self.last_full_backup_alert_at else None,
            "last_fallback_warning": self.last_fallback_warning,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AlertRecord":
        _keys(data, {"last_storage_alert_at", "last_full_backup_alert_at", "last_fallback_warning"}, "alert record")
        return cls(
            _aware_datetime(data.get("last_storage_alert_at"), "last_storage_alert_at"),
            _aware_datetime(data.get("last_full_backup_alert_at"), "last_full_backup_alert_at"),
            data.get("last_fallback_warning"),
        )


@dataclass(frozen=True)
class PersistentState:
    revision: int = 0
    scheduler: SchedulerState = field(default_factory=SchedulerState)
    transaction: TransactionRecord | None = None
    last_storage_alert_at: datetime | None = None
    last_full_backup_alert_at: datetime | None = None
    pending_settings_audit: PendingSettingsAudit | None = None
    last_fallback_warning: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.scheduler, SchedulerState):
            raise ModelError("scheduler must be SchedulerState")
        if self.transaction is not None and not isinstance(self.transaction, TransactionRecord):
            raise ModelError("transaction must be TransactionRecord or null")
        if self.pending_settings_audit is not None and not isinstance(self.pending_settings_audit, PendingSettingsAudit):
            raise ModelError("pending_settings_audit must be PendingSettingsAudit or null")
        if self.last_fallback_warning is not None and not isinstance(self.last_fallback_warning, str):
            raise ModelError("last_fallback_warning must be a string or null")
        if not isinstance(self.revision, int) or isinstance(self.revision, bool) or self.revision < 0:
            raise ModelError("revision must be a non-negative integer")

    @property
    def scheduler_record(self) -> SchedulerRecord:
        return SchedulerRecord(self.scheduler)

    @property
    def journal_record(self) -> JournalRecord:
        return JournalRecord(self.transaction, self.pending_settings_audit)

    @property
    def alert_record(self) -> AlertRecord:
        return AlertRecord(self.last_storage_alert_at, self.last_full_backup_alert_at, self.last_fallback_warning)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the three ownership records without changing caller semantics."""
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "revision": self.revision,
            "scheduler_record": self.scheduler_record.to_dict(),
            "journal_record": self.journal_record.to_dict(),
            "alert_record": self.alert_record.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PersistentState":
        if not isinstance(data, dict):
            raise ModelError("state must be an object")
        version = data.get("schema_version")
        if isinstance(version, bool) or version not in (1, STATE_SCHEMA_VERSION):
            raise ModelError(f"unsupported state schema version: {version!r}")
        revision = data.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise ModelError("revision must be an integer")

        # Schema 1 was the original flat PersistentState document. Read it
        # unchanged so an interrupted upgrade cannot strand existing state.
        if version == 1:
            _keys(data, {"schema_version", "revision", "scheduler", "transaction",
                         "last_storage_alert_at", "last_full_backup_alert_at", "pending_settings_audit",
                         "last_fallback_warning"}, "state")
            scheduler_data = data.get("scheduler", {})
            if not isinstance(scheduler_data, dict):
                raise ModelError("scheduler must be an object")
            tx_data = data.get("transaction")
            audit_data = data.get("pending_settings_audit")
            if tx_data is not None and not isinstance(tx_data, dict):
                raise ModelError("transaction must be an object or null")
            if audit_data is not None and not isinstance(audit_data, dict):
                raise ModelError("pending_settings_audit must be an object or null")
            return cls(
                revision=revision,
                scheduler=SchedulerState.from_dict(scheduler_data),
                transaction=TransactionRecord.from_dict(tx_data) if tx_data is not None else None,
                last_storage_alert_at=_aware_datetime(data.get("last_storage_alert_at"), "last_storage_alert_at"),
                last_full_backup_alert_at=_aware_datetime(data.get("last_full_backup_alert_at"), "last_full_backup_alert_at"),
                pending_settings_audit=PendingSettingsAudit.from_dict(audit_data) if audit_data is not None else None,
                last_fallback_warning=data.get("last_fallback_warning"),
            )

        _keys(data, {"schema_version", "revision", "scheduler_record", "journal_record", "alert_record"}, "state")
        scheduler_data = data.get("scheduler_record")
        journal_data = data.get("journal_record")
        alert_data = data.get("alert_record")
        if not all(isinstance(value, dict) for value in (scheduler_data, journal_data, alert_data)):
            raise ModelError("scheduler_record, journal_record and alert_record must be objects")
        scheduler_record = SchedulerRecord.from_dict(scheduler_data)
        journal_record = JournalRecord.from_dict(journal_data)
        alert_record = AlertRecord.from_dict(alert_data)
        return cls(
            revision=revision,
            scheduler=scheduler_record.scheduler,
            transaction=journal_record.transaction,
            pending_settings_audit=journal_record.pending_settings_audit,
            last_storage_alert_at=alert_record.last_storage_alert_at,
            last_full_backup_alert_at=alert_record.last_full_backup_alert_at,
            last_fallback_warning=alert_record.last_fallback_warning,
        )


def _keys(data: dict[str, Any], allowed: set[str], label: str) -> None:
    if not isinstance(data, dict):
        raise ModelError(f"{label} must be an object")
    extra = set(data) - allowed
    if extra:
        raise ModelError(f"unknown {label} fields: {', '.join(sorted(extra))}")

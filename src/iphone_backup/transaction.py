"""Restartable filesystem generation promotion, rollback and retirement engine.

The caller must hold the one ExclusiveRunLock for the entire backup/recovery
workflow. The engine revalidates the external SSD identity before every public
operation and before each destructive namespace step.
"""
from __future__ import annotations

import os
import stat
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .durability import DurabilityError, durable_candidate, fsync_directory, mount_id_for_fd, preflight_tree_mounts
from .generation import MARKER_NAME, GenerationError, GenerationMarker, read_marker, update_marker
from .models import (
    DurabilityEvidence,
    PersistentState,
    PendingSettingsAudit,
    SchedulerState,
    Slot,
    TransactionPhase,
    TransactionRecord,
    VerificationEvidence,
    VerificationLevel,
    WriterState,
    RecoveryReason,
)
from .state_store import StateStore, StateStoreError
from .verification import CompletionReceiptMissingError, has_payload_audit_evidence
from .storage import (
    StorageGuard,
    StorageIdentityError,
    StorageOperationError,
    durable_rename,
    ensure_directory,
    path_under_root,
    safe_remove_tree,
    resolve_device_backup_path,
)


class TransactionError(RuntimeError):
    """A transaction could not safely advance."""


class NeedsOperatorError(TransactionError):
    """Observed filesystem identities do not permit an unambiguous recovery."""


def current_boot_id() -> str | None:
    """Return Linux's current boot UUID, or None when it cannot be established."""
    try:
        from uuid import UUID
        return str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()))
    except (OSError, ValueError):
        return None


class TransactionManager:
    """Filesystem transaction engine driven by persisted phase and UUID evidence."""

    def __init__(
        self,
        root: Path,
        state_store: StateStore,
        storage_guard: StorageGuard,
        verification_runner: Callable[[Path, str], object],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        alert_on_fallback_warning: Callable[[str], None] | None = None,
    ):
        self.root = Path(root)
        self.state_store = state_store
        self.storage_guard = storage_guard
        self.verification_runner = verification_runner
        self.clock = clock
        self.alert_on_fallback_warning = alert_on_fallback_warning
        self._fallback_alerted_transactions: set[str] = set()
        self._fallback_audit_memo: set[str] = set()
        self.bootstrap_in_progress = False

    def _validate_storage(self) -> str:
        filesystem_type = self.storage_guard.validate()
        validate_backup_path = getattr(self.storage_guard, "validate_path_on_mount", None)
        if callable(validate_backup_path):
            validate_backup_path(self.root)
        if not isinstance(filesystem_type, str) or not filesystem_type:
            raise StorageIdentityError("storage guard did not identify the mounted filesystem type")
        try:
            root_info = self.root.lstat()
        except OSError as exc:
            raise StorageIdentityError(f"backup root is unavailable: {exc}") from exc
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise StorageIdentityError("backup root must be a real directory")
        mountpoint = Path(self.storage_guard.mountpoint)
        try:
            self.root.absolute().relative_to(mountpoint.absolute())
            path_under_root(mountpoint, self.root, allow_missing=False)
            mount_info = mountpoint.stat()
        except (ValueError, OSError, StorageOperationError) as exc:
            raise StorageIdentityError("backup root is not beneath the validated SSD mountpoint") from exc
        if root_info.st_dev != mount_info.st_dev:
            raise StorageIdentityError("backup root is not on the validated SSD filesystem")
        return filesystem_type

    def _tx(self) -> TransactionRecord:
        tx = self.state_store.load().transaction
        if tx is None:
            raise TransactionError("there is no active transaction")
        return tx

    def _path(self, value: str, *, must_exist: bool = False) -> Path:
        return path_under_root(self.root, Path(value), allow_missing=not must_exist)

    def _staging_root(self, tx: TransactionRecord) -> Path:
        """Validate either the in-place slot directory or legacy private staging path."""
        candidate = self._path(tx.candidate_path)
        active = self._path(tx.active_path)
        if candidate == active:
            relative = candidate.relative_to(self.root)
            parts = relative.parts
            if len(parts) == 2 and parts[0] in {"Backup-A", "Backup-B"}:
                return candidate
            if len(parts) == 2 and parts[0] in {"A", "B"} and parts[1] == "Backup":
                return candidate
            if len(parts) == 3 and parts[0] in {"A", "B"} and parts[1] == "Backup":
                return candidate
            raise TransactionError("in-place candidate must be the configured slot's device directory")
        relative = candidate.relative_to(self.root)
        parts = relative.parts
        if (
            len(parts) not in (2, 3)
            or parts[0] != ".staging"
            or parts[1] != tx.transaction_id
        ):
            raise TransactionError(
                "candidate must be inside its transaction-private .staging/<transaction_id> directory"
            )
        return candidate if len(parts) == 2 else candidate.parent

    def _exists(self, value: str) -> bool:
        path = self._path(value)
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise TransactionError(f"cannot inspect transaction path {path}: {exc}") from exc

    def _marker(self, path_value: str) -> GenerationMarker:
        path = self._path(path_value, must_exist=True)
        try:
            return read_marker(path)
        except GenerationError as exc:
            raise NeedsOperatorError(f"generation identity cannot be verified at {path}: {exc}") from exc

    def _assert_candidate(
        self, tx: TransactionRecord, path_value: str, *, require_durability: bool = True
    ) -> GenerationMarker:
        try:
            marker = self._marker(path_value)
        except NeedsOperatorError as exc:
            self._operator(tx, str(exc))
        if marker.generation_uuid != tx.candidate_uuid:
            self._operator(tx, f"candidate UUID mismatch at {path_value}")
        if marker.transaction_id != tx.transaction_id or marker.slot is not tx.slot:
            self._operator(tx, f"candidate transaction or slot mismatch at {path_value}")
        if marker.device_udid.casefold() != tx.device_udid.casefold() or marker.full_backup != tx.full_backup:
            self._operator(tx, f"candidate device identity or backup mode mismatch at {path_value}")
        if tx.full_backup and marker.parent_uuid is not None:
            self._operator(tx, f"full candidate unexpectedly declares an incremental parent at {path_value}")
        if not tx.full_backup and marker.parent_uuid != tx.previous_uuid:
            self._operator(tx, f"incremental candidate lineage does not match previous generation at {path_value}")
        if tx.verification.level is not VerificationLevel.NONE and marker.verification != tx.verification:
            self._operator(tx, f"candidate verification evidence changed at {path_value}")
        evidence = marker.verification
        if not has_payload_audit_evidence(evidence):
            self._operator(tx, f"candidate lacks PAYLOAD_AUDIT verification at {path_value}")
        if require_durability and marker.durability is None:
            self._operator(tx, f"candidate has no recorded filesystem durability barrier at {path_value}")
        if tx.durability is not None and marker.durability != tx.durability:
            self._operator(tx, f"candidate durability evidence changed at {path_value}")
        return marker

    def _verify_candidate(self, tx: TransactionRecord, path_value: str) -> None:
        marker = self._assert_candidate(tx, path_value)
        try:
            actual = self.verification_runner(self._path(path_value, must_exist=True), tx.device_udid)
        except CompletionReceiptMissingError:
            if (
                tx.phase in (TransactionPhase.CANDIDATE_READY, TransactionPhase.SWAP_INTENT)
                and path_value == tx.candidate_path
                and tx.candidate_path != tx.active_path
                and tx.previous_uuid is not None
                and self._exists(tx.active_path)
                and not self._exists(tx.rollback_path)
            ):
                self._operator(tx, "staged candidate lacks completion receipt; swap not applied", recovery_reason=RecoveryReason.RECEIPT_MISSING_SWAP)
            raise TransactionError("candidate verification could not be completed: completion receipt missing")
        except Exception as exc:
            raise TransactionError(f"candidate verification could not be completed: {exc}") from exc
        if not isinstance(actual, VerificationEvidence):
            self._operator(tx, "verification runner returned an invalid evidence object")
        if not has_payload_audit_evidence(actual):
            self._operator(tx, "fresh PAYLOAD_AUDIT verification failed")
        if marker.verification.file_count is None or actual.file_count != marker.verification.file_count:
            self._operator(tx, "fresh verification file count differs from recorded candidate evidence")

    def _assert_previous(self, tx: TransactionRecord, path_value: str) -> GenerationMarker:
        if tx.previous_uuid is None:
            self._operator(tx, "transaction has no previous generation identity")
        try:
            marker = self._marker(path_value)
        except NeedsOperatorError as exc:
            self._operator(tx, str(exc))
        if marker.generation_uuid != tx.previous_uuid or marker.slot is not tx.slot:
            self._operator(tx, f"previous generation identity mismatch at {path_value}")
        if marker.device_udid != tx.device_udid:
            self._operator(tx, f"previous generation belongs to a different device at {path_value}")
        if not has_payload_audit_evidence(marker.verification):
            self._operator(tx, f"previous generation lacks required verification at {path_value}")
        if marker.durability is None:
            self._operator(tx, f"previous generation has no recorded durability barrier at {path_value}")
        return marker

    def _verify_previous_generation(self, tx: TransactionRecord, path_value: str) -> None:
        """Independently decrypt and verify the previous generation before restoration."""
        marker = self._assert_previous(tx, path_value)
        try:
            actual = self.verification_runner(self._path(path_value, must_exist=True), tx.device_udid)
        except Exception as exc:
            self._operator(tx, f"previous generation verification could not be completed at {path_value}: {exc}")
        if (
            not isinstance(actual, VerificationEvidence)
            or not has_payload_audit_evidence(actual)
            or actual.file_count != marker.verification.file_count
        ):
            self._operator(tx, f"previous generation failed fresh PAYLOAD_AUDIT verification at {path_value}")

    def _verify_other_slot_fallback(self, tx: TransactionRecord) -> None:
        """Verify the non-target slot; ordinary in-place writes require it to be accepted."""
        if tx.transaction_id in self._fallback_audit_memo:
            return
        other_slot = Slot.B if tx.slot is Slot.A else Slot.A

        def note_attention(reason: str) -> None:
            if self.bootstrap_in_progress and "missing" in reason:
                import logging
                logging.getLogger("iphone_backup").info("bootstrap: non-target slot %s is not populated yet", other_slot.value)
                self._fallback_audit_memo.add(tx.transaction_id)
                return
            message = f"non-target slot {other_slot.value} needs attention: {reason}"
            self._persist(replace(tx, recovery_note=message, recovery_reason=RecoveryReason.FALLBACK_ATTENTION))
            if self.alert_on_fallback_warning is not None and tx.transaction_id not in self._fallback_alerted_transactions:
                self._fallback_alerted_transactions.add(tx.transaction_id)
                try:
                    self.alert_on_fallback_warning(message)
                except Exception as exc:
                    import logging
                    logging.getLogger("iphone_backup").exception(
                        "could not deliver fallback-warning alert: %s", exc
                    )
            raise TransactionError(
                f"refusing to modify slot {tx.slot.value}: the other slot {other_slot.value} is not a verified accepted backup"
            )

        try:
            other_slot_root = self.root / other_slot.value / "Backup"
            if not other_slot_root.exists() and (self.root / f"Backup-{other_slot.value}").exists():
                other_slot_root = self.root / f"Backup-{other_slot.value}"
            fallback_dir = resolve_device_backup_path(self.root, other_slot_root, tx.device_udid)
            fallback_value = str(fallback_dir)
        except Exception as exc:
            note_attention(f"cannot resolve non-target slot path ({type(exc).__name__})")
            return
        try:
            fallback_exists = self._exists(fallback_value)
        except Exception as exc:
            note_attention(f"cannot inspect non-target slot ({type(exc).__name__})")
            return
        if not fallback_exists:
            note_attention(f"non-target fallback slot {other_slot.value} is missing")
            return
        try:
            marker = self._marker(fallback_value)
        except NeedsOperatorError as exc:
            note_attention(f"non-target fallback slot {other_slot.value} has no valid generation marker: {exc}")
            return
        if marker.slot is not other_slot or marker.device_udid.casefold() != tx.device_udid.casefold() or not has_payload_audit_evidence(marker.verification) or marker.durability is None:
            note_attention(f"non-target fallback slot {other_slot.value} is not recorded as PAYLOAD_AUDIT restore-ready")
            return
        try:
            actual = self.verification_runner(self._path(fallback_value, must_exist=True), tx.device_udid)
        except Exception as exc:
            note_attention(f"non-target fallback slot {other_slot.value} failed full payload verification: {exc}")
            return
        if not isinstance(actual, VerificationEvidence) or not has_payload_audit_evidence(actual) or actual.file_count != marker.verification.file_count:
            note_attention(f"non-target fallback slot {other_slot.value} failed PAYLOAD_AUDIT verification")
            return
        self._fallback_audit_memo.add(tx.transaction_id)
        warning = self.state_store.load().last_fallback_warning
        if warning is not None and warning.startswith(f"non-target slot {other_slot.value} "):
            self.state_store.update(lambda state: replace(state, last_fallback_warning=None), clear_fallback_warning=True)
        current = self._tx()
        if current.recovery_reason is RecoveryReason.FALLBACK_ATTENTION:
            self._persist(replace(current, recovery_note=None, recovery_reason=RecoveryReason.NONE))
        return

    def _persist(self, tx: TransactionRecord, *, scheduler: SchedulerState | None = None) -> None:
        def transform(state: PersistentState) -> PersistentState:
            if state.transaction is None or state.transaction.transaction_id != tx.transaction_id:
                raise TransactionError("persisted transaction identity changed unexpectedly")
            return PersistentState(
                revision=state.revision,
                scheduler=scheduler if scheduler is not None else state.scheduler,
                transaction=tx,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=(tx.recovery_note if tx.recovery_reason is RecoveryReason.FALLBACK_ATTENTION else state.last_fallback_warning),
            )
        try:
            self.state_store.update(transform)
        except StateStoreError as exc:
            raise TransactionError(f"cannot persist transaction phase {tx.phase.value}: {exc}") from exc

    def _phase(self, tx: TransactionRecord, phase: TransactionPhase) -> TransactionRecord:
        updated = replace(
            tx, phase=phase,
            recovery_note=(tx.recovery_note if tx.recovery_reason in (RecoveryReason.FALLBACK_ATTENTION, RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS) else None),
            recovery_reason=(tx.recovery_reason if tx.recovery_reason in (RecoveryReason.FALLBACK_ATTENTION, RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS) else RecoveryReason.NONE),
            operator_resume_phase=None
        )
        self._persist(updated)
        return updated

    def _sync_visible_rename(self, *paths: str) -> None:
        """Repeat both namespace durability barriers for a rename found during recovery.

        A visible rename is not proof that its parent-directory entries survived
        a crash. Flush the parents of every possible source and destination
        before the journal is allowed to acknowledge the recovered move.
        """
        self._validate_storage()
        parents = sorted({str(Path(value).parent) for value in paths})
        for value in parents:
            parent_fd = self._open_parent_for_generation(Path(value))
            try:
                os.fsync(parent_fd)
            except OSError as exc:
                raise TransactionError(
                    f"cannot durably reconcile recovered rename parent {value}: {exc}"
                ) from exc
            finally:
                os.close(parent_fd)
        self._validate_storage()

    def _operator(self, tx: TransactionRecord, reason: str, *, recovery_reason: RecoveryReason = RecoveryReason.NONE) -> None:
        resume_phase = tx.operator_resume_phase or tx.phase
        updated = replace(
            tx,
            phase=TransactionPhase.NEEDS_OPERATOR,
            recovery_note=reason[:1000],
            recovery_reason=recovery_reason,
            operator_resume_phase=(
                resume_phase if resume_phase is not TransactionPhase.NEEDS_OPERATOR else None
            ),
        )
        try:
            self._persist(updated)
        except TransactionError as exc:
            # Never hide failure to persist the operator-required state. Keep the
            # NeedsOperatorError type so callers preserve all transaction paths
            # instead of treating this as an ordinary retryable backup failure.
            raise NeedsOperatorError(
                f"{reason}; additionally, could not persist NEEDS_OPERATOR state: {exc}"
            ) from exc
        raise NeedsOperatorError(reason)


    def begin_preparing(self, tx: TransactionRecord) -> None:
        """Persist transaction intent before creating or modifying a working candidate."""
        self._validate_storage()
        if tx.phase is not TransactionPhase.PREPARING:
            raise TransactionError("new transaction must begin in PREPARING")
        if tx.writer_state is not WriterState.NOT_STARTED or tx.writer_pgid is not None:
            raise TransactionError("new transactions must begin before the backup writer starts")
        in_place = tx.candidate_path == tx.active_path
        self._staging_root(tx)
        if self.state_store.load().transaction is not None:
            raise TransactionError("another transaction is already active")
        for value in (tx.candidate_path, tx.active_path, tx.rollback_path,
                      tx.rejected_path, tx.quarantine_path):
            self._path(value)
        if in_place:
            if self._exists(tx.active_path):
                if tx.previous_uuid is None:
                    if not tx.full_backup:
                        raise TransactionError("damaged target predecessor requires a full replacement")
                    warning = (
                        f"target predecessor in slot {tx.slot.value} is not accepted; "
                        "the slot is work in progress and will be replaced by a full backup"
                    )
                    tx = replace(
                        tx, recovery_note=warning,
                        recovery_reason=RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS,
                    )
                else:
                    self._assert_previous(tx, tx.active_path)
            elif tx.previous_uuid is not None:
                raise TransactionError("previous generation UUID was supplied but active path is absent")
        else:
            if self._exists(tx.candidate_path):
                raise TransactionError("candidate path already exists before PREPARING")
            if self._exists(tx.active_path):
                if tx.previous_uuid is None:
                    raise TransactionError("active generation exists but transaction has no previous UUID")
                self._assert_previous(tx, tx.active_path)
            elif tx.previous_uuid is not None:
                raise TransactionError("previous generation UUID was supplied but active path is absent")
        for value in (tx.rollback_path, tx.rejected_path, tx.quarantine_path):
            if self._exists(value):
                raise TransactionError(f"transaction destination already exists: {value}")
        try:
            self.state_store.update(
                lambda state: PersistentState(
                    revision=state.revision,
                    scheduler=state.scheduler,
                    transaction=tx,
                    last_storage_alert_at=state.last_storage_alert_at,
                    last_full_backup_alert_at=state.last_full_backup_alert_at,
                    pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
                )
            )
        except StateStoreError as exc:
            raise TransactionError(f"cannot persist PREPARING intent: {exc}") from exc

    def mark_writer_starting(self, transaction_id: str) -> None:
        tx = self._tx()
        if tx.transaction_id != transaction_id or tx.phase is not TransactionPhase.PREPARING:
            raise TransactionError("writer start requires its persisted PREPARING transaction")
        if tx.writer_state is not WriterState.NOT_STARTED:
            raise TransactionError("writer lifecycle is not in NOT_STARTED state")
        self._persist(replace(
            tx, writer_state=WriterState.STARTING, writer_pgid=None, writer_boot_id=None
        ))

    def confirm_writer_stopped(self, transaction_id: str) -> None:
        """Accept explicit operator attestation for a crash during unrecorded startup."""
        tx = self._tx()
        if tx.transaction_id != transaction_id or tx.phase not in (
            TransactionPhase.PREPARING, TransactionPhase.NEEDS_OPERATOR
        ):
            raise TransactionError("writer-stop confirmation requires its active transaction")
        if (
            tx.phase is TransactionPhase.NEEDS_OPERATOR
            and tx.operator_resume_phase is not TransactionPhase.PREPARING
        ):
            raise TransactionError("manual writer-stop confirmation is not valid for this transaction phase")
        if tx.writer_state is not WriterState.STARTING or tx.writer_pgid is not None:
            raise TransactionError(
                "manual writer-stop confirmation is only valid when startup began but no process group was persisted"
            )
        if tx.phase is TransactionPhase.NEEDS_OPERATOR:
            tx = replace(
                tx,
                phase=TransactionPhase.PREPARING,
                recovery_note=None,
                operator_resume_phase=None,
            )
        self._persist(replace(tx, writer_state=WriterState.STOPPED, writer_boot_id=None))

    def mark_writer_running(self, transaction_id: str, process_group_id: int) -> None:
        tx = self._tx()
        if tx.transaction_id != transaction_id or tx.phase is not TransactionPhase.PREPARING:
            raise TransactionError("writer start confirmation requires its PREPARING transaction")
        if tx.writer_state is not WriterState.STARTING:
            raise TransactionError("writer process group arrived outside STARTING state")
        self._persist(replace(
            tx,
            writer_state=WriterState.RUNNING,
            writer_pgid=process_group_id,
            writer_boot_id=current_boot_id(),
        ))

    def mark_writer_stopped(self, transaction_id: str) -> None:
        tx = self._tx()
        if tx.transaction_id != transaction_id or tx.phase not in (
            TransactionPhase.PREPARING, TransactionPhase.NEEDS_OPERATOR
        ):
            raise TransactionError("writer stop confirmation requires its active transaction")
        if tx.writer_state not in (WriterState.STARTING, WriterState.RUNNING):
            if tx.writer_state is WriterState.STOPPED:
                return
            raise TransactionError("writer stop confirmation arrived outside an active writer lifecycle")
        self._persist(replace(tx, writer_state=WriterState.STOPPED, writer_boot_id=None))

    def abort_preparing(self, *, writer_stopped: bool) -> str:
        """Leave an interrupted in-place target as unaccepted WIP; clean only legacy staging."""
        if not writer_stopped:
            raise TransactionError("WIP cleanup requires confirmed writer exit and reaping")
        self._validate_storage()
        tx = self._tx()
        in_place = tx.candidate_path == tx.active_path
        allowed = {TransactionPhase.PREPARING}
        if in_place:
            allowed.update({
                TransactionPhase.CANDIDATE_READY,
                TransactionPhase.SWAP_INTENT,
                TransactionPhase.NEW_INSTALLED,
                TransactionPhase.INSTALLED_VERIFIED,
            })
        if tx.phase not in allowed:
            raise TransactionError("transaction phase cannot be abandoned before commit")
        if tx.writer_state not in (WriterState.NOT_STARTED, WriterState.STOPPED):
            raise TransactionError("WIP cleanup requires a persisted STOPPED writer state")
        candidate = self._path(tx.candidate_path)
        if in_place:
            # PREPARING is persisted before fallback verification. If the writer
            # never started, preserve any old acceptance metadata byte-for-byte.
            # Once the writer has been started/stopped, the target is WIP and its
            # receipt/marker must be absent regardless of how far it progressed.
            if tx.writer_state is not WriterState.NOT_STARTED and self._exists(tx.active_path):
                directory_fd = os.open(
                    candidate,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                )
                try:
                    for name in (MARKER_NAME, ".backup-complete.json"):
                        try:
                            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise NeedsOperatorError(f"refusing to clear unsafe WIP metadata: {name}")
                        os.unlink(name, dir_fd=directory_fd)
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        else:
            marker_path = candidate / MARKER_NAME
            try:
                marker_path.lstat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise TransactionError(
                    f"cannot establish marker absence before staging cleanup: {exc}"
                ) from exc
            else:
                raise TransactionError(
                    "marked candidate must be preserved for restartable registration recovery"
                )
            safe_remove_tree(self.root, self._staging_root(tx))

        def clear(state: PersistentState) -> PersistentState:
            current = state.transaction
            if current is None or current.transaction_id != tx.transaction_id:
                raise TransactionError("transaction changed while aborting WIP")
            return PersistentState(
                revision=state.revision,
                scheduler=replace(state.scheduler, pending_slot=tx.slot),
                transaction=None,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
            )
        self.state_store.update(clear)
        self._fallback_alerted_transactions.discard(tx.transaction_id)
        self._fallback_audit_memo.discard(tx.transaction_id)
        return "aborted"
    
    def register_candidate(self, tx: TransactionRecord) -> None:
        """Register a closed, marked and verified candidate before any slot rename."""
        self._validate_storage()
        if tx.phase is not TransactionPhase.PREPARING:
            raise TransactionError("new candidate must enter as PREPARING")
        current = self.state_store.load().transaction
        if current is None or current.transaction_id != tx.transaction_id or current.phase is not TransactionPhase.PREPARING:
            raise TransactionError("candidate registration requires its persisted PREPARING transaction")
        if current.writer_state is not WriterState.STOPPED:
            raise TransactionError("candidate registration requires a persisted STOPPED writer state")
        tx = current
        for value in (tx.candidate_path, tx.active_path, tx.rollback_path,
                      tx.rejected_path, tx.quarantine_path):
            self._path(value)
        candidate_marker = self._assert_candidate(
            tx, tx.candidate_path, require_durability=False
        )
        in_place = tx.candidate_path == tx.active_path
        if not in_place:
            if self._exists(tx.active_path):
                if tx.previous_uuid is None:
                    if not tx.full_backup:
                        raise TransactionError("damaged target predecessor requires a full replacement")
                    warning = f"target predecessor in slot {tx.slot.value} could not be adopted; installing a full replacement"
                    tx = replace(
                        tx, recovery_note=warning,
                        recovery_reason=RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS,
                    )
                    self._persist(tx)
                    if self.alert_on_fallback_warning is not None:
                        self.alert_on_fallback_warning(warning)
                else:
                    previous_marker = self._assert_previous(tx, tx.active_path)
                    if previous_marker.device_udid.casefold() != candidate_marker.device_udid.casefold():
                        raise TransactionError("candidate and previous generation device identities differ")
            elif tx.previous_uuid is not None:
                raise TransactionError("previous generation UUID was supplied but active path is absent")
        for value in (tx.rollback_path, tx.rejected_path, tx.quarantine_path):
            if self._exists(value):
                raise TransactionError(f"transaction destination already exists: {value}")
        filesystem_type = self._validate_storage()
        barrier = durable_candidate(self._path(tx.candidate_path, must_exist=True), filesystem_type=filesystem_type)
        self._validate_storage()
        durability = DurabilityEvidence(
            method=str(barrier["method"]),
            filesystem_type=str(barrier["filesystem_type"]),
            regular_files=int(barrier["regular_files"]),
            completed_at=datetime.fromtimestamp(int(barrier["completed_unix_ns"]) / 1_000_000_000, timezone.utc),
        )
        updated_marker = replace(candidate_marker, durability=durability)
        update_marker(
            self._path(tx.candidate_path, must_exist=True),
            updated_marker,
            expected_generation_uuid=tx.candidate_uuid,
            expected_transaction_id=tx.transaction_id,
        )
        self._validate_storage()
        candidate_marker = self._assert_candidate(tx, tx.candidate_path, require_durability=True)
        self._verify_candidate(tx, tx.candidate_path)
        if tx.previous_uuid is not None and not in_place:
            # The staged-copy transaction still retains the target predecessor.
            self._verify_previous_generation(tx, tx.active_path)
        self._verify_other_slot_fallback(tx)
        # The fallback helper persists attention notes; refresh the transaction
        # before carrying that note into candidate registration.
        tx = self._tx()
        keep_warning = tx.recovery_reason in (
            RecoveryReason.FALLBACK_ATTENTION,
            RecoveryReason.TARGET_PREDECESSOR_WORK_IN_PROGRESS,
        )
        warning_note = tx.recovery_note if keep_warning else None
        warning_reason = tx.recovery_reason if keep_warning else RecoveryReason.NONE
        ready = replace(
            tx, phase=TransactionPhase.CANDIDATE_READY, recovery_note=warning_note,
            recovery_reason=warning_reason,
            verification=candidate_marker.verification, durability=durability,
        )
        try:
            self.state_store.update(
                lambda state: PersistentState(
                    revision=state.revision,
                    scheduler=state.scheduler,
                    transaction=ready,
                    last_storage_alert_at=state.last_storage_alert_at,
                    last_full_backup_alert_at=state.last_full_backup_alert_at,
                    pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
                )
            )
        except StateStoreError as exc:
            raise TransactionError(f"cannot register candidate: {exc}") from exc

    def verify_other_slot_fallback_before_write(self, tx: TransactionRecord) -> None:
        """Require the non-target accepted backup before any in-place target mutation."""
        if tx.candidate_path != tx.active_path:
            raise TransactionError("pre-write fallback check is reserved for in-place transactions")
        self._verify_other_slot_fallback(tx)

    def promote(self) -> str:
        """Promote a registered candidate, commit scheduler credit, then retire old data."""
        self._validate_storage()
        tx = self._tx()
        if tx.phase is TransactionPhase.CANDIDATE_READY:
            tx = self._phase(tx, TransactionPhase.SWAP_INTENT)
        return self._continue_forward(tx)

    def resolve_operator_state(self, transaction_id: str, action: str) -> str:
        """Explicitly resume a committed transaction or roll back a pre-commit one.

        The operator must supply the exact transaction ID. Post-commit state can
        only resume forward; pre-commit state can only roll back to a freshly
        verified previous generation.
        """
        self._validate_storage()
        tx = self._tx()
        if tx.phase is not TransactionPhase.NEEDS_OPERATOR:
            raise TransactionError("there is no NEEDS_OPERATOR transaction to resolve")
        if transaction_id != tx.transaction_id:
            raise TransactionError("transaction ID confirmation does not match persisted state")
        resume_phase = tx.operator_resume_phase
        if resume_phase is None:
            raise NeedsOperatorError(
                "original transaction phase is unavailable; manual reconciliation is required"
            )

        post_commit_phases = {
            TransactionPhase.COMMITTED,
            TransactionPhase.RETIRE_INTENT,
            TransactionPhase.RETIRING,
            TransactionPhase.DONE,
        }
        if tx.writer_state not in (WriterState.NOT_STARTED, WriterState.STOPPED):
            raise NeedsOperatorError("writer process-group exit is not confirmed")
        if action == "abandon-unapplied-swap":
            if resume_phase not in (TransactionPhase.CANDIDATE_READY, TransactionPhase.SWAP_INTENT) or tx.recovery_reason not in (
                RecoveryReason.RECEIPT_MISSING_SWAP,
                RecoveryReason.ABANDONMENT_IN_PROGRESS,
            ):
                raise TransactionError("abandon-unapplied-swap is only permitted for a receipt-less unapplied swap")
            if tx.previous_uuid is None:
                raise NeedsOperatorError("unapplied swap has no recorded active predecessor")
            if not self._exists(tx.active_path) or self._exists(tx.rollback_path):
                raise NeedsOperatorError("active predecessor is missing or swap state is ambiguous; refusing to abandon")
            try:
                self._verify_previous_generation(tx, tx.active_path)
            except NeedsOperatorError:
                # Preserve the original receipt-less diagnosis so this explicit
                # abandonment action remains retryable after a transient audit failure.
                latest = self._tx()
                if latest.recovery_reason is not tx.recovery_reason or latest.recovery_note != tx.recovery_note:
                    self._persist(replace(
                        latest,
                        recovery_note=tx.recovery_note,
                        recovery_reason=tx.recovery_reason,
                    ))
                raise
            intent = replace(
                tx,
                phase=TransactionPhase.NEEDS_OPERATOR,
                operator_resume_phase=resume_phase,
                recovery_note="abandonment in progress",
                recovery_reason=RecoveryReason.ABANDONMENT_IN_PROGRESS,
            )
            self._persist(intent)
            candidate_path = Path(intent.candidate_path)
            if self._exists(intent.candidate_path):
                marker_path = candidate_path / MARKER_NAME
                marker_present = self._exists(str(marker_path))
                if marker_present:
                    self._assert_candidate(intent, intent.candidate_path)
                else:
                    with os.scandir(candidate_path) as iterator:
                        remaining = next(iterator, None)
                    if remaining is not None:
                        raise NeedsOperatorError(
                            "markerless candidate still contains data; refusing to abandon"
                        )
                self._delete_generation_tree(candidate_path, intent.candidate_uuid, intent.slot)
            else:
                if candidate_path.parent.exists():
                    try:
                        parent_fd = self._open_parent_for_generation(candidate_path.parent)
                    except (OSError, StorageOperationError) as exc:
                        raise NeedsOperatorError(f"cannot confirm absent candidate parent durability: {exc}") from exc
                    try:
                        os.fsync(parent_fd)
                    except OSError as exc:
                        raise NeedsOperatorError(f"cannot durably sync absent candidate parent: {exc}") from exc
                    finally:
                        os.close(parent_fd)
            self.state_store.update(lambda state: PersistentState(
                revision=state.revision, scheduler=state.scheduler, transaction=None,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
            ))
            self._fallback_alerted_transactions.discard(tx.transaction_id)
            self._fallback_audit_memo.discard(tx.transaction_id)
            return "unapplied-swap-abandoned"

        if action == "abandon-in-place-wip":
            if (
                resume_phase is not TransactionPhase.INSTALLED_VERIFIED
                or tx.candidate_path != tx.active_path
                or tx.recovery_reason not in (
                    RecoveryReason.IN_PLACE_VERIFICATION_FAILED,
                    RecoveryReason.ABANDONMENT_IN_PROGRESS,
                )
            ):
                raise TransactionError(
                    "abandon-in-place-wip is only permitted for an unverified in-place target at INSTALLED_VERIFIED"
                )
            if not self._exists(tx.active_path):
                raise NeedsOperatorError("in-place WIP target is missing; refusing to abandon")
            intent = replace(
                tx,
                recovery_note="in-place WIP abandonment in progress",
                recovery_reason=RecoveryReason.ABANDONMENT_IN_PROGRESS,
            )
            self._persist(intent)
            target = self._path(intent.active_path, must_exist=True)
            try:
                directory_fd = os.open(
                    target,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                )
            except OSError as exc:
                raise NeedsOperatorError(
                    f"could not safely open in-place WIP directory for abandonment: {exc}"
                ) from exc
            try:
                for name in (MARKER_NAME, ".backup-complete.json"):
                    try:
                        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise NeedsOperatorError(
                            f"refusing to clear unsafe in-place WIP metadata: {name}"
                        )
                    os.unlink(name, dir_fd=directory_fd)
                os.fsync(directory_fd)
            except OSError as exc:
                raise NeedsOperatorError(
                    f"could not durably clear in-place WIP acceptance metadata: {exc}"
                ) from exc
            finally:
                os.close(directory_fd)
            self.state_store.update(lambda state: PersistentState(
                revision=state.revision,
                scheduler=replace(state.scheduler, pending_slot=intent.slot),
                transaction=None,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
            ))
            self._fallback_alerted_transactions.discard(intent.transaction_id)
            self._fallback_audit_memo.discard(intent.transaction_id)
            return "in-place-wip-abandoned"

        if action == "resume":
            if resume_phase not in post_commit_phases:
                raise TransactionError("forward resume is only permitted for a committed transaction")
            self._verify_candidate(tx, tx.active_path)
            resumed = replace(
                tx,
                phase=resume_phase,
                recovery_note=None,
                operator_resume_phase=None,
            )
            self._persist(resumed)
            return self._continue_retirement(resumed)

        if action == "rollback":
            if resume_phase in post_commit_phases:
                raise TransactionError("a committed generation cannot be rolled back")
            if tx.candidate_path == tx.active_path:
                # The target predecessor was intentionally overwritten in place.
                # The other slot is the recovery point; discard only acceptance
                # metadata and leave the target as WIP for a later full retry.
                self._verify_other_slot_fallback(tx)
                preparing = replace(
                    tx,
                    phase=TransactionPhase.PREPARING,
                    recovery_note=None,
                    recovery_reason=RecoveryReason.NONE,
                    operator_resume_phase=None,
                )
                self._persist(preparing)
                return self.abort_preparing(writer_stopped=True)
            if tx.recovery_reason is RecoveryReason.ABANDONMENT_IN_PROGRESS and not self._exists(tx.candidate_path):
                raise NeedsOperatorError(
                    "Abandonment is already in progress; re-run resolve with action abandon-unapplied-swap to finish safely before attempting any rollback."
                )
            if tx.previous_uuid is None:
                raise NeedsOperatorError("no previous generation exists to restore safely")
            previous_locations = []
            for value in (tx.active_path, tx.rollback_path):
                if self._exists(value):
                    try:
                        marker = self._marker(value)
                    except NeedsOperatorError:
                        continue
                    if marker.generation_uuid == tx.previous_uuid:
                        previous_locations.append(value)
            if len(previous_locations) != 1:
                raise NeedsOperatorError(
                    "previous generation is missing or duplicated; no automatic rollback is safe"
                )
            self._verify_previous_generation(tx, previous_locations[0])
            resumed = replace(
                tx,
                phase=TransactionPhase.ROLLBACK_INTENT,
                recovery_note=None,
                operator_resume_phase=None,
            )
            self._persist(resumed)
            return self._continue_rollback(resumed)

        raise TransactionError("resolution action must be 'resume' or 'rollback'")

    def recover(self) -> str:
        """Resume the one persisted transaction from observed UUIDs and its phase."""
        self._validate_storage()
        state = self.state_store.load()
        tx = state.transaction
        if tx is None:
            return "idle"
        # The first bootstrap Full A is the sole case allowed to start without
        # an accepted fallback. Reconstruct that exception after a process
        # restart from the persisted scheduler state and transaction identity.
        if (
            tx.phase in {
                TransactionPhase.PREPARING,
                TransactionPhase.CANDIDATE_READY,
                TransactionPhase.SWAP_INTENT,
                TransactionPhase.INSTALLED_VERIFIED,
                TransactionPhase.NEW_INSTALLED,
            }
            and tx.slot is Slot.A
            and tx.full_backup
            and state.scheduler.bootstrap_completed_at is None
            and state.scheduler.last_success_at is None
        ):
            self.bootstrap_in_progress = True
        if tx.phase is TransactionPhase.NEEDS_OPERATOR:
            raise NeedsOperatorError(tx.recovery_note or "transaction requires operator resolution")
        if tx.writer_state not in (WriterState.NOT_STARTED, WriterState.STOPPED):
            raise NeedsOperatorError("writer process-group exit is not confirmed")
        if tx.phase in {
            TransactionPhase.CANDIDATE_READY,
            TransactionPhase.SWAP_INTENT,
            TransactionPhase.OLD_PARKED,
            TransactionPhase.NEW_INSTALLED,
            TransactionPhase.INSTALLED_VERIFIED,
        }:
            if tx.phase is TransactionPhase.CANDIDATE_READY:
                tx = self._phase(tx, TransactionPhase.SWAP_INTENT)
            return self._continue_forward(tx)
        if tx.phase in {
            TransactionPhase.COMMITTED,
            TransactionPhase.RETIRE_INTENT,
            TransactionPhase.RETIRING,
        }:
            return self._continue_retirement(tx)
        if tx.phase in {
            TransactionPhase.ROLLBACK_INTENT,
            TransactionPhase.CANDIDATE_REJECT_INTENT,
            TransactionPhase.CANDIDATE_REJECTED,
            TransactionPhase.PREVIOUS_RESTORE_INTENT,
            TransactionPhase.PREVIOUS_RESTORED,
            TransactionPhase.ROLLED_BACK,
        }:
            return self._continue_rollback(tx)
        if tx.phase is TransactionPhase.PREPARING:
            marker_path = self._path(tx.candidate_path, must_exist=False) / MARKER_NAME
            try:
                marker_path.lstat()
                marker_exists = True
            except FileNotFoundError:
                marker_exists = False
            except OSError as exc:
                self._operator(tx, f"candidate marker presence is ambiguous: {exc}")
            if marker_exists:
                if tx.candidate_path == tx.active_path:
                    # An in-place PREPARING journal points at the predecessor
                    # directory until a new candidate marker with this transaction
                    # identity is published. Do not mistake the predecessor marker
                    # for completed writer output when startup never occurred.
                    try:
                        observed = self._marker(tx.candidate_path)
                    except NeedsOperatorError:
                        raise
                    is_candidate_marker = (
                        observed.generation_uuid == tx.candidate_uuid
                        and observed.transaction_id == tx.transaction_id
                        and observed.slot is tx.slot
                    )
                    if not is_candidate_marker:
                        if tx.writer_state in (WriterState.NOT_STARTED, WriterState.STOPPED):
                            self.abort_preparing(writer_stopped=True)
                            return "aborted"
                        self._operator(tx, "in-place marker does not match the candidate transaction")
                    if tx.writer_state is WriterState.NOT_STARTED:
                        self._operator(tx, "candidate marker exists although the writer was never started")
                if tx.writer_state is not WriterState.STOPPED:
                    self._operator(tx, "candidate marker exists without persisted writer-stop confirmation")
                self._assert_candidate(tx, tx.candidate_path, require_durability=False)
                self.register_candidate(tx)
                return self.promote()
            if tx.writer_state in (WriterState.STARTING, WriterState.RUNNING):
                self._operator(tx, "PREPARING transaction cannot establish that its backup writer has stopped")
            self.abort_preparing(writer_stopped=True)
            return "aborted"
        if tx.phase is TransactionPhase.DONE:
            return self._clear_done(tx)
        raise TransactionError(f"unsupported transaction phase: {tx.phase.value}")

    def rollback(self) -> str:
        """Begin explicit pre-commit rollback; committed transactions cannot roll back."""
        self._validate_storage()
        tx = self._tx()
        if tx.phase in {
            TransactionPhase.COMMITTED,
            TransactionPhase.RETIRE_INTENT,
            TransactionPhase.RETIRING,
            TransactionPhase.DONE,
        }:
            raise TransactionError("a committed transaction cannot be rolled back")
        if tx.phase is TransactionPhase.NEEDS_OPERATOR:
            raise NeedsOperatorError(tx.recovery_note or "transaction requires operator resolution")
        if tx.phase is not TransactionPhase.ROLLBACK_INTENT:
            tx = self._phase(tx, TransactionPhase.ROLLBACK_INTENT)
        return self._continue_rollback(tx)

    def _continue_forward(self, tx: TransactionRecord) -> str:
        while True:
            in_place = tx.candidate_path == tx.active_path
            if in_place and tx.phase is TransactionPhase.SWAP_INTENT:
                self._verify_other_slot_fallback(tx)
                self._verify_candidate(tx, tx.active_path)
                tx = self._phase(tx, TransactionPhase.NEW_INSTALLED)
                continue
            if in_place and tx.phase is TransactionPhase.OLD_PARKED:
                tx = self._phase(tx, TransactionPhase.NEW_INSTALLED)
                continue
            if tx.phase is TransactionPhase.SWAP_INTENT:
                # Legacy staged transactions protect their predecessor through
                # the rollback path; the peer-slot fallback gate is in-place only.
                tx = self._tx()
                active = self._exists(tx.active_path)
                staged = self._exists(tx.candidate_path)
                parked = self._exists(tx.rollback_path)
                if tx.previous_uuid is not None:
                    if active and not parked and staged:
                        self._assert_previous(tx, tx.active_path)
                        # Validate the staged candidate before moving the only
                        # active generation out of its slot.
                        self._verify_candidate(tx, tx.candidate_path)
                        ensure_directory(self.root, Path(tx.rollback_path).parent)
                        durable_rename(self.root, Path(tx.active_path), Path(tx.rollback_path))
                        self._assert_previous(tx, tx.rollback_path)
                        parked = True
                    elif not active and parked and staged:
                        self._assert_previous(tx, tx.rollback_path)
                        self._sync_visible_rename(tx.active_path, tx.rollback_path)
                    elif active and parked and not staged:
                        self._assert_candidate(tx, tx.active_path)
                        self._assert_previous(tx, tx.rollback_path)
                        self._sync_visible_rename(
                            tx.active_path, tx.rollback_path, tx.candidate_path
                        )
                        tx = self._phase(tx, TransactionPhase.NEW_INSTALLED)
                        continue
                    else:
                        self._operator(tx, "ambiguous paths at SWAP_INTENT")
                elif active or parked:
                    if active and staged and not parked and tx.full_backup and tx.previous_uuid is None:
                        ensure_directory(self.root, Path(tx.quarantine_path).parent)
                        durable_rename(self.root, Path(tx.active_path), Path(tx.quarantine_path))
                        active = False
                    elif active and not staged:
                        self._assert_candidate(tx, tx.active_path)
                        self._sync_visible_rename(tx.candidate_path, tx.active_path)
                        tx = self._phase(tx, TransactionPhase.NEW_INSTALLED)
                        continue
                    else:
                        self._operator(tx, "unexpected active or rollback path at initial SWAP_INTENT")
                tx = self._phase(tx, TransactionPhase.OLD_PARKED)
                continue

            if tx.phase is TransactionPhase.OLD_PARKED:
                active = self._exists(tx.active_path)
                staged = self._exists(tx.candidate_path)
                if active and not staged:
                    self._assert_candidate(tx, tx.active_path)
                    self._sync_visible_rename(tx.candidate_path, tx.active_path)
                elif not active and staged:
                    self._assert_candidate(tx, tx.candidate_path)
                    ensure_directory(self.root, Path(tx.active_path).parent)
                    durable_rename(self.root, Path(tx.candidate_path), Path(tx.active_path))
                else:
                    self._operator(tx, "ambiguous paths at OLD_PARKED")
                if tx.previous_uuid is not None:
                    self._assert_previous(tx, tx.rollback_path)
                tx = self._phase(tx, TransactionPhase.NEW_INSTALLED)
                continue

            if tx.phase is TransactionPhase.NEW_INSTALLED:
                self._assert_candidate(tx, tx.active_path)
                if tx.previous_uuid is not None and not in_place:
                    self._assert_previous(tx, tx.rollback_path)
                elif not in_place and self._exists(tx.rollback_path):
                    self._operator(tx, "unexpected rollback generation for first backup")
                tx = self._phase(tx, TransactionPhase.INSTALLED_VERIFIED)
                continue

            if tx.phase is TransactionPhase.INSTALLED_VERIFIED:
                if tx.durability is None:
                    self._operator(tx, "candidate has no recorded filesystem durability barrier")
                try:
                    self._verify_candidate(tx, tx.active_path)
                except TransactionError as candidate_error:
                    if in_place:
                        self._operator(
                            tx,
                            f"in-place target remains work in progress after verification failure: {candidate_error}",
                            recovery_reason=RecoveryReason.IN_PLACE_VERIFICATION_FAILED,
                        )
                    if tx.previous_uuid is None:
                        self._operator(
                            tx,
                            f"first-generation candidate cannot be verified; no previous generation exists: {candidate_error}",
                        )
                    try:
                        self._verify_previous_generation(tx, tx.rollback_path)
                    except NeedsOperatorError as previous_error:
                        self._operator(
                            tx,
                            f"candidate verification failed ({candidate_error}); previous generation also failed independent verification ({previous_error})",
                        )
                    # No scheduler credit has been written yet. Restore only a
                    # previous generation that has just passed fresh verification.
                    tx = self._phase(tx, TransactionPhase.ROLLBACK_INTENT)
                    return self._continue_rollback(tx)
                if tx.previous_uuid is not None and not in_place:
                    self._verify_previous_generation(tx, tx.rollback_path)
                if in_place:
                    self._verify_other_slot_fallback(tx)
                tx = self._tx()
                now = self.clock()
                if now.tzinfo is None or now.utcoffset() is None:
                    raise TransactionError("transaction clock must return a timezone-aware timestamp")

                def commit(state: PersistentState) -> PersistentState:
                    current = state.transaction
                    if current is None or current.transaction_id != tx.transaction_id:
                        raise TransactionError("transaction changed before logical commit")
                    if current.phase is not TransactionPhase.INSTALLED_VERIFIED:
                        raise TransactionError("transaction phase changed before logical commit")
                    if state.pending_settings_audit is not None:
                        raise TransactionError("a previous committed generation still has a pending settings audit")
                    scheduler = state.scheduler
                    # Wall clocks can step backwards while a backup is running.
                    # Scheduler timestamps are monotonic so a verified, installed
                    # generation cannot become permanently uncommittable.
                    scheduler_time = max(
                        value for value in (
                            now,
                            scheduler.last_success_at,
                            scheduler.last_full_a_at,
                            scheduler.last_full_b_at,
                        ) if value is not None
                    )
                    full_a = max(value for value in (now, scheduler.last_full_a_at) if value is not None) if tx.full_backup and tx.slot is Slot.A else scheduler.last_full_a_at
                    full_b = max(value for value in (now, scheduler.last_full_b_at) if value is not None) if tx.full_backup and tx.slot is Slot.B else scheduler.last_full_b_at
                    full_a_anchor = (
                        scheduler.full_a_anchor_at or scheduler.last_full_a_at or scheduler_time
                        if tx.full_backup and tx.slot is Slot.A
                        else scheduler.full_a_anchor_at
                    )
                    scheduler = replace(
                        scheduler,
                        last_success_at=scheduler_time,
                        last_slot=tx.slot,
                        last_full_a_at=full_a,
                        last_full_b_at=full_b,
                        full_a_anchor_at=full_a_anchor,
                        pending_slot=None if scheduler.pending_slot is tx.slot else scheduler.pending_slot,
                        attempt_started_at=None,
                        attempt_deadline_warned_at=None,
                        full_prewarned_stages=(),
                        last_attempt_failure_reason=None,
                        attempt_failure_count=0,
                        attempt_next_retry_at=None,
                        bootstrap_completed_at=(scheduler.bootstrap_completed_at or scheduler_time) if full_a is not None and full_b is not None else scheduler.bootstrap_completed_at,
                    )
                    return PersistentState(
                        revision=state.revision,
                        scheduler=scheduler,
                        transaction=replace(
                            tx,
                            phase=TransactionPhase.COMMITTED,
                            recovery_note=(tx.recovery_note if tx.recovery_reason is RecoveryReason.FALLBACK_ATTENTION else None),
                            recovery_reason=(tx.recovery_reason if tx.recovery_reason is RecoveryReason.FALLBACK_ATTENTION else RecoveryReason.NONE),
                        ),
                        last_storage_alert_at=state.last_storage_alert_at,
                        last_full_backup_alert_at=state.last_full_backup_alert_at,
                        pending_settings_audit=PendingSettingsAudit(
                            generation_uuid=tx.candidate_uuid,
                            active_path=tx.active_path,
                            device_udid=tx.device_udid,
                            captured_at=now,
                        ),
                        last_fallback_warning=state.last_fallback_warning,
                    )
                self.state_store.update(commit)
                tx = replace(tx, phase=TransactionPhase.COMMITTED, recovery_note=(tx.recovery_note if tx.recovery_reason is RecoveryReason.FALLBACK_ATTENTION else None), recovery_reason=(tx.recovery_reason if tx.recovery_reason is RecoveryReason.FALLBACK_ATTENTION else RecoveryReason.NONE))
                return self._continue_retirement(tx)

            if tx.phase in {
                TransactionPhase.COMMITTED,
                TransactionPhase.RETIRE_INTENT,
                TransactionPhase.RETIRING,
            }:
                return self._continue_retirement(tx)
            if tx.phase is TransactionPhase.NEEDS_OPERATOR:
                raise NeedsOperatorError(tx.recovery_note or "transaction requires operator resolution")
            raise TransactionError(f"cannot advance forward from {tx.phase.value}")

    def _continue_retirement(self, tx: TransactionRecord) -> str:
        self._validate_storage()
        if tx.candidate_path == tx.active_path:
            self._verify_candidate(tx, tx.active_path)
            if tx.phase in (TransactionPhase.COMMITTED, TransactionPhase.RETIRE_INTENT, TransactionPhase.RETIRING):
                tx = self._phase(tx, TransactionPhase.DONE)
            if tx.phase is TransactionPhase.DONE:
                return self._clear_done(tx)
            raise TransactionError(f"cannot finish in-place transaction from {tx.phase.value}")
        try:
            self._verify_candidate(tx, tx.active_path)
        except NeedsOperatorError:
            raise
        except StorageOperationError as exc:
            self._operator(
                tx,
                f"committed active generation path is missing or unsafe; previous generation is preserved: {exc}",
            )
        except TransactionError as exc:
            self._operator(
                tx,
                f"committed active generation cannot be freshly verified; previous generation is preserved: {exc}",
            )
        while True:
            self._validate_storage()
            self._assert_candidate(tx, tx.active_path)
            if tx.phase is TransactionPhase.COMMITTED:
                if tx.previous_uuid is not None:
                    self._assert_previous(tx, tx.rollback_path)
                tx = self._phase(tx, TransactionPhase.RETIRE_INTENT)
                continue

            if tx.phase is TransactionPhase.RETIRE_INTENT:
                if tx.previous_uuid is None:
                    tx = self._phase(tx, TransactionPhase.DONE)
                    continue
                quarantine_exists = self._exists(tx.quarantine_path)
                rollback_exists = self._exists(tx.rollback_path)
                if quarantine_exists and not rollback_exists:
                    self._assert_previous(tx, tx.quarantine_path)
                    self._sync_visible_rename(tx.rollback_path, tx.quarantine_path)
                elif rollback_exists and not quarantine_exists:
                    self._assert_previous(tx, tx.rollback_path)
                    ensure_directory(self.root, Path(tx.quarantine_path).parent)
                    durable_rename(self.root, Path(tx.rollback_path), Path(tx.quarantine_path))
                    self._assert_previous(tx, tx.quarantine_path)
                else:
                    self._operator(tx, "ambiguous rollback/quarantine paths at RETIRE_INTENT")
                tx = self._phase(tx, TransactionPhase.RETIRING)
                continue

            if tx.phase is TransactionPhase.RETIRING:
                if tx.previous_uuid is not None:
                    self._retire_quarantine(tx)
                tx = self._phase(tx, TransactionPhase.DONE)
                continue

            if tx.phase is TransactionPhase.DONE:
                return self._clear_done(tx)
            raise TransactionError(f"cannot retire from {tx.phase.value}")

    def _retire_quarantine(self, tx: TransactionRecord) -> None:
        path = self._path(tx.quarantine_path)
        if not self._exists(tx.quarantine_path):
            fsync_directory(path.parent)
            return
        if self._exists(tx.rollback_path):
            self._operator(tx, "both rollback and quarantine paths exist during retirement")
        marker_path = path / ".iphone-backup-generation.json"
        if marker_path.exists() or marker_path.is_symlink():
            self._assert_previous(tx, tx.quarantine_path)
        self._delete_generation_tree(path, tx.previous_uuid or "", tx.slot)

    def _delete_generation_tree(self, root: Path, expected_uuid: str, slot: Slot) -> None:
        """Delete a retired generation resumably through pinned directory descriptors."""
        root = self._path(str(root), must_exist=True)
        parent_fd = -1
        root_fd = -1
        backup_root_fd = -1
        try:
            parent_fd = self._open_parent_for_generation(root.parent)
            root_info = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
                raise NeedsOperatorError("quarantine is not a real directory")
            root_fd = os.open(
                root.name,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            opened_root = os.fstat(root_fd)
            if (opened_root.st_dev, opened_root.st_ino) != (root_info.st_dev, root_info.st_ino):
                raise NeedsOperatorError("quarantine changed while opening")
            backup_root_fd = self._open_parent_for_generation(self.root)
            backup_mount_id = mount_id_for_fd(backup_root_fd)
            if mount_id_for_fd(root_fd) != backup_mount_id:
                raise NeedsOperatorError("quarantine root is a nested mountpoint")
            if opened_root.st_dev != self.root.stat().st_dev:
                raise NeedsOperatorError("quarantine is not on the backup filesystem")

            marker_name = ".iphone-backup-generation.json"
            try:
                marker_info = os.stat(marker_name, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                with os.scandir(root_fd) as iterator:
                    remaining = next(iterator, None)
                if remaining is not None:
                    raise NeedsOperatorError("quarantine marker is missing but data remains")
                os.rmdir(root.name, dir_fd=parent_fd)
                os.fsync(parent_fd)
                return
            if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_nlink != 1:
                raise NeedsOperatorError("quarantine marker is not a single-link regular file")
            marker = self._marker(str(root))
            if marker.generation_uuid != expected_uuid or marker.slot is not slot:
                raise NeedsOperatorError("quarantine generation identity does not match retirement intent")
            try:
                preflight_tree_mounts(root_fd, backup_mount_id, root)
            except DurabilityError as exc:
                raise NeedsOperatorError(f"quarantine tree failed mount preflight: {exc}") from exc

            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)

            def remove_contents(directory_fd: int, display_path: Path) -> None:
                with os.scandir(directory_fd) as iterator:
                    names = sorted(entry.name for entry in iterator)
                for name in names:
                    if display_path == root and name == marker_name:
                        continue
                    child_path = display_path / name
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if info.st_dev != opened_root.st_dev or stat.S_ISLNK(info.st_mode):
                        raise NeedsOperatorError(f"unsafe entry in quarantine: {child_path}")
                    if stat.S_ISDIR(info.st_mode):
                        child_fd = os.open(name, flags, dir_fd=directory_fd)
                        try:
                            opened = os.fstat(child_fd)
                            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                raise NeedsOperatorError(f"quarantine directory changed: {child_path}")
                            if mount_id_for_fd(child_fd) != backup_mount_id:
                                raise NeedsOperatorError(f"nested mountpoint in quarantine: {child_path}")
                            remove_contents(child_fd, child_path)
                            os.fsync(child_fd)
                        finally:
                            os.close(child_fd)
                        os.rmdir(name, dir_fd=directory_fd)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        file_fd = os.open(
                            name,
                            getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                            dir_fd=directory_fd,
                        )
                        try:
                            opened = os.fstat(file_fd)
                            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                raise NeedsOperatorError(f"quarantine file changed: {child_path}")
                            if mount_id_for_fd(file_fd) != backup_mount_id:
                                raise NeedsOperatorError(f"nested mountpoint in quarantine: {child_path}")
                        finally:
                            os.close(file_fd)
                        os.unlink(name, dir_fd=directory_fd)
                    else:
                        raise NeedsOperatorError(f"unsupported entry in quarantine: {child_path}")
                    os.fsync(directory_fd)

            remove_contents(root_fd, root)
            final_marker = os.stat(marker_name, dir_fd=root_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(final_marker.st_mode)
                or final_marker.st_nlink != 1
                or (final_marker.st_dev, final_marker.st_ino) != (marker_info.st_dev, marker_info.st_ino)
            ):
                raise NeedsOperatorError("quarantine marker changed before final removal")
            os.unlink(marker_name, dir_fd=root_fd)
            os.fsync(root_fd)
            final_root = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
            if (final_root.st_dev, final_root.st_ino) != (root_info.st_dev, root_info.st_ino):
                raise NeedsOperatorError("quarantine directory identity changed before removal")
            os.rmdir(root.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except NeedsOperatorError:
            raise
        except (OSError, DurabilityError) as exc:
            raise NeedsOperatorError(f"cannot safely retire quarantine generation: {exc}") from exc
        finally:
            if root_fd >= 0:
                os.close(root_fd)
            if backup_root_fd >= 0:
                os.close(backup_root_fd)
            if parent_fd >= 0:
                os.close(parent_fd)

    def _open_parent_for_generation(self, parent: Path) -> int:
        """Open a generation's parent under the backup root using pinned descriptors."""
        parent = self._path(str(parent), must_exist=True)
        from .storage import _open_directory_beneath
        return _open_directory_beneath(self.root, parent)

    def _continue_rollback(self, tx: TransactionRecord) -> str:
        while True:
            self._validate_storage()
            if tx.phase is TransactionPhase.PREPARING:
                tx = self._phase(tx, TransactionPhase.ROLLBACK_INTENT)
                continue
            if tx.phase is TransactionPhase.ROLLBACK_INTENT:
                tx = self._phase(tx, TransactionPhase.CANDIDATE_REJECT_INTENT)
                continue

            if tx.phase is TransactionPhase.CANDIDATE_REJECT_INTENT:
                rejected = self._exists(tx.rejected_path)
                sources: list[str] = []
                for value in (tx.active_path, tx.candidate_path):
                    if self._exists(value):
                        try:
                            marker = self._marker(value)
                        except NeedsOperatorError:
                            if value == tx.active_path and tx.previous_uuid is not None:
                                continue
                            raise
                        if marker.generation_uuid == tx.candidate_uuid and marker.transaction_id == tx.transaction_id:
                            # A PREPARING candidate may have a valid identity
                            # marker but no promotion durability barrier yet.
                            # Rollback must still be able to reject that exact
                            # unregistered candidate after validating identity.
                            self._assert_candidate(tx, value, require_durability=False)
                            sources.append(value)
                if rejected:
                    self._assert_candidate(tx, tx.rejected_path, require_durability=False)
                    if not sources:
                        self._sync_visible_rename(
                            tx.active_path, tx.candidate_path, tx.rejected_path
                        )
                    if sources:
                        self._operator(tx, "candidate exists at both rejected and source paths")
                else:
                    if len(sources) != 1:
                        self._operator(tx, "candidate is missing or duplicated during rollback")
                    ensure_directory(self.root, Path(tx.rejected_path).parent)
                    durable_rename(self.root, Path(sources[0]), Path(tx.rejected_path))
                    self._assert_candidate(tx, tx.rejected_path, require_durability=False)
                tx = self._phase(tx, TransactionPhase.CANDIDATE_REJECTED)
                continue

            if tx.phase is TransactionPhase.CANDIDATE_REJECTED:
                tx = self._phase(tx, TransactionPhase.PREVIOUS_RESTORE_INTENT)
                continue

            if tx.phase is TransactionPhase.PREVIOUS_RESTORE_INTENT:
                if tx.previous_uuid is not None:
                    active = self._exists(tx.active_path)
                    parked = self._exists(tx.rollback_path)
                    if active and not parked:
                        self._verify_previous_generation(tx, tx.active_path)
                        if Path(tx.rollback_path).parent.exists():
                            self._sync_visible_rename(tx.rollback_path, tx.active_path)
                        else:
                            # No parking directory means the previous generation
                            # was never moved; only confirm the active namespace.
                            self._sync_visible_rename(tx.active_path)
                    elif not active and parked:
                        self._verify_previous_generation(tx, tx.rollback_path)
                        ensure_directory(self.root, Path(tx.active_path).parent)
                        durable_rename(self.root, Path(tx.rollback_path), Path(tx.active_path))
                        self._assert_previous(tx, tx.active_path)
                    else:
                        self._operator(tx, "ambiguous paths while restoring previous generation")
                elif self._exists(tx.active_path) or self._exists(tx.rollback_path):
                    self._operator(tx, "unexpected generation path during first-backup rollback")
                tx = self._phase(tx, TransactionPhase.PREVIOUS_RESTORED)
                continue

            if tx.phase is TransactionPhase.PREVIOUS_RESTORED:
                def finish_rollback(state: PersistentState) -> PersistentState:
                    current = state.transaction
                    if current is None or current.transaction_id != tx.transaction_id:
                        raise TransactionError("transaction changed during rollback")
                    return PersistentState(
                        revision=state.revision,
                        scheduler=replace(state.scheduler, pending_slot=tx.slot),
                        transaction=replace(tx, phase=TransactionPhase.ROLLED_BACK, recovery_note=None),
                        last_storage_alert_at=state.last_storage_alert_at,
                        last_full_backup_alert_at=state.last_full_backup_alert_at,
                        pending_settings_audit=state.pending_settings_audit,
                        last_fallback_warning=state.last_fallback_warning,
                    )
                self.state_store.update(finish_rollback)
                tx = replace(tx, phase=TransactionPhase.ROLLED_BACK, recovery_note=None)
                continue

            if tx.phase is TransactionPhase.ROLLED_BACK:
                return self._clear_done(tx)
            if tx.phase is TransactionPhase.NEEDS_OPERATOR:
                raise NeedsOperatorError(tx.recovery_note or "transaction requires operator resolution")
            raise TransactionError(f"cannot continue rollback from {tx.phase.value}")

    def _clear_done(self, tx: TransactionRecord) -> str:
        def clear(state: PersistentState) -> PersistentState:
            current = state.transaction
            if current is not None and current.transaction_id != tx.transaction_id:
                raise TransactionError("refusing to clear a different transaction")
            return PersistentState(
                revision=state.revision,
                scheduler=state.scheduler,
                transaction=None,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
            last_fallback_warning=state.last_fallback_warning,
            )
        self.state_store.update(clear)
        self._fallback_alerted_transactions.discard(tx.transaction_id)
        self._fallback_audit_memo.discard(tx.transaction_id)
        return "rolled_back" if tx.phase is TransactionPhase.ROLLED_BACK else "committed"

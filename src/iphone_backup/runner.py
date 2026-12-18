"""Single-run orchestration for discovery, staging, verification and A/B commit."""
from __future__ import annotations

import importlib.metadata
import logging
import os
import plistlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .adoption import AdoptionError, LegacyGenerationAdopter
from .alerts import AlertService
from .backup_tool import (
    BackupToolConfig,
    BackupToolError,
    LowSpaceError,
    PymobiledeviceBackupTool,
    ShutdownIncompleteError,
)
from .config import BackupConfig
from .device_discovery import BonjourDeviceDiscovery, DeviceDiscoveryError
from .generation import GenerationError, GenerationMarker, read_marker, write_marker
from .locking import ExclusiveRunLock, LockBusyError, LockError
from .inplace import InPlaceBackupUpdater, InPlaceError
from .retry import RetryState, RetryStateStore, RetryStateError
from .models import PendingSettingsAudit, PersistentState, SchedulerState, Slot, TransactionPhase, TransactionRecord, WriterState
from .monitor import assess_storage
from .notifications import (
    EmailNotifier,
    NotificationDispatcher,
    NtfyNotifier,
    SecretToolTokenProvider,
)
from .scheduler import plan_next_backup, set_pending_slot
from .settings_audit import SettingsAudit, SettingsAuditError
from .settings_inventory import PyiosbackupSettingsInventory, SettingsInventoryError
from .state_store import StateStore, StateStoreError
from .storage import (
    StorageGuard, StorageIdentityError, StorageOperationError, available_bytes,
    durable_rename, ensure_directory, resolve_device_backup_path,
)
from .transaction import NeedsOperatorError, TransactionError, TransactionManager, current_boot_id
from .verification import EncryptedBackupVerifier, VerificationConfig, VerificationError


class BackupRunner:
    def __init__(self, config: BackupConfig, *, logger: logging.Logger | None = None):
        self.config = config
        self.logger = logger or logging.getLogger("iphone_backup")
        self._pending_storage_warning = False
        self._pending_storage_free_bytes: int | None = None
        self.storage_guard = StorageGuard(config.storage_mountpoint, config.filesystem_uuid)
        self.state_store = StateStore(config.state_directory / "state.json")
        self.retry_state = RetryStateStore(config.state_directory / "retry-state.json")
        self.lock = ExclusiveRunLock(config.lock_path)
        self.verifier = EncryptedBackupVerifier(VerificationConfig(
            device_udid=config.device_udid,
            keyring_service=config.keyring_service,
            secret_tool=config.secret_tool,
        ))
        self.settings_inventory = PyiosbackupSettingsInventory(self.verifier)
        self.settings_audit = SettingsAudit(config.state_directory / "settings-audit")
        self.discovery = BonjourDeviceDiscovery(
            config.device_udid,
            timeout_seconds=config.discovery_timeout_seconds,
        )
        self.adopter = LegacyGenerationAdopter(
            config.backup_root,
            self.storage_guard,
            self.verifier.verify,
        )
        email = None
        if config.notifications.email_sender and config.notifications.email_recipient:
            email = EmailNotifier(
                config.notifications.sendmail or "/usr/bin/msmtp",
                config.notifications.email_sender,
                config.notifications.email_recipient,
            )
        iphone = None
        if config.notifications.ntfy_server and config.notifications.ntfy_topic:
            token_provider = SecretToolTokenProvider(
                config.notifications.ntfy_token_service,
                config.notifications.ntfy_token_key,
                config.secret_tool,
            )
            iphone = NtfyNotifier(
                config.notifications.ntfy_server,
                config.notifications.ntfy_topic,
                token_provider,
            )
        self.dispatcher = NotificationDispatcher(email=email, iphone=iphone)
        self.notifications_configured = email is not None and iphone is not None
        self.alerts = AlertService(
            self.state_store,
            self.dispatcher,
            timezone_name=config.timezone_name,
            min_free_bytes=config.min_free_bytes,
            alert_free_bytes=config.alert_free_bytes,
        )
        self.transaction_manager = TransactionManager(
            config.backup_root,
            self.state_store,
            self.storage_guard,
            verification_runner=self.verifier.verify,
        )
        self.inplace_updater = InPlaceBackupUpdater(
            config,
            self.storage_guard,
            self.state_store,
            self.verifier,
            free_space_probe=self._validated_free_space,
            logger=self.logger,
            settings_inventory_callback=self.settings_inventory.inventory_from_backup,
        )

    def _validated_free_space(self, path: Path, now: datetime | None = None) -> int:
        """Revalidate SSD identity and send a throttled warning if transfer space is low."""
        self.storage_guard.validate()
        validate_backup_path = getattr(self.storage_guard, "validate_path_on_mount", None)
        if callable(validate_backup_path):
            validate_backup_path(self.config.backup_root)
        free = available_bytes(path)
        if free < self.config.alert_free_bytes:
            # Notification I/O is deliberately deferred until the writer has
            # exited. The 30-second storage probe must never wait on SMTP/HTTP.
            self._pending_storage_warning = True
            self._pending_storage_free_bytes = free
        return free

    def _flush_pending_storage_warning(self, now: datetime, *, writer_stopped: bool) -> None:
        """Deliver a deferred low-space warning after the probe/writer path has returned."""
        if not self._pending_storage_warning:
            return
        free = self._pending_storage_free_bytes
        if writer_stopped:
            try:
                self.storage_guard.validate()
                free = available_bytes(self.config.storage_mountpoint)
            except Exception:
                # The last observed low-space reading is still useful if the
                # SSD disappeared during shutdown or cannot be revalidated.
                self.logger.exception("could not refresh free-space reading before deferred alert")
        if free is None:
            self.logger.error("low-space condition was observed but no free-space reading was retained")
            return
        try:
            self.alerts.storage_alert(free, now)
        except Exception:
            self.logger.exception("could not deliver deferred low-space warning")
        if not writer_stopped:
            try:
                self.alerts.operational_alert(
                    "The low-space stop was requested, but the backup writer's exit could not be confirmed. The target slot remains unavailable pending recovery.",
                    now,
                )
            except Exception:
                self.logger.exception("could not deliver unconfirmed-writer shutdown warning")

    def _info_plist_signature(self, candidate_path: Path) -> tuple[int, int, int, int, int] | None:
        info_path = candidate_path / "Info.plist"
        try:
            info = info_path.lstat()
        except FileNotFoundError:
            return None
        import stat
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BackupToolError("backup Info.plist must be a single-link regular file")
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    def _tool_version(self) -> str:
        try:
            return importlib.metadata.version("pymobiledevice3")
        except importlib.metadata.PackageNotFoundError as exc:
            raise BackupToolError("pymobiledevice3 package version cannot be identified") from exc

    def _path_exists(self, path: Path) -> bool:
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False

    def _refuse_missing_journal_with_existing_data(self) -> bool:
        """Detect lost host state before an empty journal can start a new transaction."""
        if self.state_store.has_persisted_state():
            return False
        root = self.config.backup_root
        try:
            info = root.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StorageOperationError(f"cannot inspect backup root before journal initialization: {exc}") from exc
        import stat
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise StorageOperationError("backup root must be a real directory")
        try:
            with os.scandir(root) as entries:
                return next(entries, None) is not None
        except OSError as exc:
            raise StorageOperationError(f"cannot inspect backup root contents before journal initialization: {exc}") from exc

    def _update_pending_slot(self, slot: Slot) -> None:
        self.state_store.update(
            lambda state: PersistentState(
                revision=state.revision,
                scheduler=set_pending_slot(state.scheduler, slot),
                transaction=state.transaction,
                pending_settings_audit=state.pending_settings_audit,
            )
        )

    @staticmethod
    def _marker_entry_present(marker_path: Path) -> bool:
        try:
            marker_path.lstat()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            # An unreadable marker path is ambiguous; preserving staging is safer.
            return True

    def _abort_preparing_if_safe(self, writer_stopped: bool) -> None:
        current = self.state_store.load().transaction
        if current is None or current.phase is not TransactionPhase.PREPARING:
            return
        if not self._writer_exit_confirmed(current):
            self.logger.critical("preserving PREPARING staging because writer exit is not proven")
            return
        if writer_stopped or current.writer_state in (WriterState.NOT_STARTED, WriterState.STOPPED):
            marker = Path(current.candidate_path) / ".iphone-backup-generation.json"
            if self._marker_entry_present(marker):
                # Marker publication may have succeeded even if registration or
                # its final state write failed. Preserve the candidate so restart
                # can revalidate and complete registration idempotently.
                self.logger.critical(
                    "preserving marked PREPARING candidate for restartable registration recovery"
                )
                return
            self.transaction_manager.abort_preparing(writer_stopped=True)

    def _writer_exit_confirmed(self, transaction: TransactionRecord) -> bool:
        if transaction.writer_state in (WriterState.NOT_STARTED, WriterState.STOPPED):
            return True
        if transaction.writer_state is WriterState.STARTING or transaction.writer_pgid is None:
            return False
        observed_boot_id = current_boot_id()
        if (
            transaction.writer_boot_id is not None
            and observed_boot_id is not None
            and observed_boot_id != transaction.writer_boot_id
        ):
            # A process group ID is not meaningful across host reboots; the
            # old writer cannot survive a confirmed boot transition.
            self.transaction_manager.mark_writer_stopped(transaction.transaction_id)
            return True
        try:
            os.killpg(transaction.writer_pgid, 0)
            return False
        except ProcessLookupError:
            self.transaction_manager.mark_writer_stopped(transaction.transaction_id)
            return True
        except OSError:
            # Permission errors and other ambiguous outcomes mean the group may
            # still exist; preserving staging is the only safe decision.
            return False

    def _recover_interrupted_preparing(self) -> str | None:
        transaction = self.state_store.load().transaction
        if transaction is None or transaction.phase is not TransactionPhase.PREPARING:
            return None
        if not self._writer_exit_confirmed(transaction):
            self.logger.warning(
                "backup writer process group is active or its exit cannot be proven; preserving PREPARING transaction"
            )
            return "writer-still-running"
        current = self.state_store.load().transaction
        if current is None:
            return None
        candidate = Path(current.candidate_path)
        marker = candidate / ".iphone-backup-generation.json"
        if self._marker_entry_present(marker):
            if current.writer_state is not WriterState.STOPPED:
                self.logger.critical("candidate marker exists without persisted writer-stop confirmation")
                return "writer-state-unknown"
            return None
        result = self.transaction_manager.abort_preparing(writer_stopped=True)
        self.logger.warning("removed incomplete PREPARING candidate after persisted writer-stop confirmation")
        return result


    def _committed_transaction_needs_recovery(self) -> bool:
        """Distinguish a post-commit retirement failure from a failed backup attempt."""
        try:
            transaction = self.state_store.load().transaction
        except Exception:
            return False
        return transaction is not None and transaction.phase in {
            TransactionPhase.COMMITTED,
            TransactionPhase.RETIRE_INTENT,
            TransactionPhase.RETIRING,
            TransactionPhase.DONE,
        }

    def _clear_pending_settings_audit(self, pending: PendingSettingsAudit) -> None:
        def clear(state: PersistentState) -> PersistentState:
            current = state.pending_settings_audit
            if current is None:
                return state
            if current.generation_uuid != pending.generation_uuid:
                raise SettingsAuditError("pending settings audit identity changed during completion")
            return replace(state, pending_settings_audit=None)

        self.state_store.update(clear)

    def _defer_settings_audit_failure(
        self,
        pending: PendingSettingsAudit,
        error: Exception,
        now: datetime,
    ) -> bool:
        """Retry transient supplemental-audit failures three times without blocking backups."""
        attempts = pending.attempts + 1
        if attempts >= 3:
            slot_name = Path(pending.active_path).parent.name
            slot = slot_name.removeprefix("Backup-")
            try:
                self.settings_audit.capture_failure(
                    generation_uuid=pending.generation_uuid,
                    slot=slot if slot in {"A", "B"} else "unknown",
                    captured_at=pending.captured_at,
                    error_type=type(error).__name__,
                )
                self._clear_pending_settings_audit(pending)
            except (SettingsAuditError, StateStoreError):
                self.logger.exception(
                    "could not durably record incomplete settings audit for generation %s",
                    pending.generation_uuid,
                )
                return False
            self.logger.error(
                "settings audit for committed generation %s remained incomplete after %s attempts (%s); backup scheduling continues",
                pending.generation_uuid,
                attempts,
                type(error).__name__,
            )
            return True

        delay = timedelta(minutes=15 * (2 ** (attempts - 1)))
        updated = replace(
            pending,
            attempts=attempts,
            next_retry_at=now + delay,
            last_error=type(error).__name__,
        )
        try:
            def save_retry(state: PersistentState) -> PersistentState:
                current = state.pending_settings_audit
                if current is None or current.generation_uuid != pending.generation_uuid:
                    raise SettingsAuditError("pending settings audit identity changed during retry scheduling")
                return replace(state, pending_settings_audit=updated)

            self.state_store.update(save_retry)
        except (SettingsAuditError, StateStoreError):
            self.logger.exception(
                "could not persist retry for supplemental settings audit %s",
                pending.generation_uuid,
            )
            return False
        self.logger.warning(
            "supplemental settings audit %s failed (%s); retry %s is scheduled for %s",
            pending.generation_uuid,
            type(error).__name__,
            attempts + 1,
            updated.next_retry_at.isoformat(),
        )
        return False

    def _complete_latest_settings_audit(
        self,
        marker,
        inventory: dict[str, str] | None = None,
        inventory_error: Exception | None = None,
        now: datetime | None = None,
    ) -> None:
        """Use the verifier's in-memory manifest; retry audit errors without affecting commit."""
        if marker is None:
            return
        retry_now = now or datetime.now(timezone.utc)
        try:
            pending = self.state_store.load().pending_settings_audit
            if pending is not None and pending.generation_uuid != marker.generation_uuid:
                if not self._complete_pending_settings_audit(retry_now):
                    self.settings_audit.capture_failure(
                        generation_uuid=marker.generation_uuid,
                        slot=marker.slot.value,
                        captured_at=marker.created_at,
                        error_type="PreviousAuditStillPending",
                    )
                    return
                pending = self.state_store.load().pending_settings_audit

            if pending is None:
                active_path = self.inplace_updater.last_committed_path
                if active_path is None:
                    raise RuntimeError("committed backup path is unavailable for settings audit")
                new_pending = PendingSettingsAudit(
                    generation_uuid=marker.generation_uuid,
                    active_path=str(active_path),
                    device_udid=self.config.device_udid,
                    captured_at=marker.created_at,
                )
                self.state_store.update(
                    lambda state: replace(state, pending_settings_audit=new_pending)
                    if state.pending_settings_audit is None else state
                )
                pending = self.state_store.load().pending_settings_audit

            if pending is None or pending.generation_uuid != marker.generation_uuid:
                raise SettingsAuditError("pending settings audit does not identify the committed generation")

            if inventory_error is not None:
                self._defer_settings_audit_failure(pending, inventory_error, retry_now)
                return
            if inventory is None:
                self._complete_pending_settings_audit(retry_now)
                return

            try:
                self.settings_audit.capture(
                    inventory,
                    generation_uuid=marker.generation_uuid,
                    captured_at=marker.created_at,
                )
                self._clear_pending_settings_audit(pending)
            except SettingsAuditError as exc:
                self._defer_settings_audit_failure(pending, exc, retry_now)
        except Exception:
            self.logger.exception(
                "supplemental settings audit could not be completed for generation %s; backup remains committed",
                marker.generation_uuid,
            )

    def _complete_pending_settings_audit(self, now: datetime | None = None) -> bool:
        """Complete a pending audit or schedule bounded retries without blocking backups."""
        now = now or datetime.now(timezone.utc)
        pending = self.state_store.load().pending_settings_audit
        if pending is None:
            return True
        if pending.next_retry_at is not None and now < pending.next_retry_at:
            return False

        try:
            existing = self.settings_audit.record_for_generation(pending.generation_uuid)
            if existing is not None:
                if existing.get("status", "complete") == "incomplete":
                    self._clear_pending_settings_audit(pending)
                    self.logger.error(
                        "settings audit for committed generation %s was previously recorded as incomplete (%s); backup scheduling may continue",
                        pending.generation_uuid,
                        existing.get("error_type", "unknown"),
                    )
                    return True
                existing_entries = existing.get("current_entries")
                if not isinstance(existing_entries, dict):
                    raise SettingsAuditError("existing settings audit record has no inventory")
                captured_at = datetime.fromisoformat(
                    str(existing.get("captured_at", "")).replace("Z", "+00:00")
                )
                self.settings_audit.capture(
                    existing_entries,
                    generation_uuid=pending.generation_uuid,
                    captured_at=captured_at,
                )
                self._clear_pending_settings_audit(pending)
                return True

            active_path = Path(pending.active_path)
            marker = read_marker(active_path)
            if marker.generation_uuid != pending.generation_uuid:
                raise SettingsAuditError("pending audit generation no longer matches the active backup")
            if marker.device_udid.casefold() != pending.device_udid.casefold():
                raise SettingsAuditError("pending audit device identity does not match the active backup")
            inventory = self.settings_inventory.inventory(active_path, pending.device_udid)
        except (SettingsInventoryError, GenerationError, SettingsAuditError) as exc:
            return self._defer_settings_audit_failure(pending, exc, now)
        except StateStoreError:
            self.logger.exception(
                "settings audit state could not be updated for committed generation %s",
                pending.generation_uuid,
            )
            return False

        try:
            changes = self.settings_audit.capture(
                inventory,
                generation_uuid=pending.generation_uuid,
                captured_at=pending.captured_at,
            )
            self._clear_pending_settings_audit(pending)
            self.logger.info(
                "settings audit completed for generation %s: %s identifiable artifacts, %s changes",
                pending.generation_uuid, len(inventory), len(changes),
            )
            return True
        except SettingsAuditError as exc:
            return self._defer_settings_audit_failure(pending, exc, now)
        except StateStoreError:
            self.logger.exception(
                "settings audit state could not be updated for committed generation %s",
                pending.generation_uuid,
            )
            return False

    def initialize_state(
        self, *, confirm_device_udid: str, confirm_backup_root: str,
        confirm_writer_stopped: bool, archive_legacy_state: bool = False,
    ) -> str:
        """Explicitly adopt existing A/B generations and bootstrap a fresh journal."""
        self.lock.acquire()
        try:
            self.storage_guard.validate()
            if not confirm_writer_stopped:
                raise TransactionError(
                    "initialization requires explicit confirmation that all legacy backup writers have stopped"
                )
            if confirm_device_udid.casefold() != self.config.device_udid.casefold():
                raise TransactionError("device UDID confirmation does not match configuration")
            if confirm_backup_root != str(self.config.backup_root):
                raise TransactionError("backup-root confirmation does not match the canonical configured path")
            has_legacy_state = self.state_store.has_persisted_state()
            if has_legacy_state and not archive_legacy_state:
                raise TransactionError(
                    "state journal already exists; use --archive-legacy-state only for the stopped legacy schema-1 runner"
                )

            ensure_directory(self.config.storage_mountpoint, self.config.backup_root)
            allowed_names = {"Backup-A", "Backup-B"}
            with os.scandir(self.config.backup_root) as iterator:
                names = {entry.name for entry in iterator}
            unexpected = names - allowed_names
            if unexpected:
                raise TransactionError(
                    "backup root contains transaction or unknown entries; manual reconciliation is required"
                )

            adopted: dict[Slot, tuple[GenerationMarker, datetime]] = {}
            for slot in (Slot.A, Slot.B):
                slot_root = self.config.backup_root / f"Backup-{slot.value}"
                try:
                    slot_info = slot_root.lstat()
                except FileNotFoundError:
                    continue
                import stat
                if stat.S_ISLNK(slot_info.st_mode) or not stat.S_ISDIR(slot_info.st_mode):
                    raise TransactionError(f"{slot_root.name} must be a real directory")
                device_path = resolve_device_backup_path(
                    self.config.backup_root, slot_root, self.config.device_udid
                )
                if not device_path.exists():
                    continue
                marker = self.adopter.adopt(
                    device_path,
                    slot=slot,
                    device_udid=self.config.device_udid,
                )
                backup_date = marker.created_at
                status_path = device_path / "Status.plist"
                try:
                    status_info = status_path.lstat()
                    if stat.S_ISREG(status_info.st_mode) and status_info.st_nlink == 1:
                        status = plistlib.loads(status_path.read_bytes())
                        candidate_date = status.get("Date") if isinstance(status, dict) else None
                        if isinstance(candidate_date, datetime):
                            if candidate_date.tzinfo is None:
                                candidate_date = candidate_date.replace(tzinfo=timezone.utc)
                            backup_date = candidate_date.astimezone(timezone.utc)
                except (OSError, ValueError, plistlib.InvalidFileException):
                    # The generation has already passed the encrypted-manifest
                    # verifier. If legacy Status.plist lacks a usable date,
                    # marker creation time is the only trustworthy baseline.
                    pass
                adopted[slot] = (marker, backup_date)

            legacy_state = self.state_store.archive_legacy_state() if has_legacy_state else None
            if legacy_state is None:
                if adopted:
                    latest_slot, (_, latest_date) = max(
                        adopted.items(), key=lambda item: (item[1][1], item[0].value)
                    )
                    marker_a = adopted.get(Slot.A, (None, None))[0]
                    marker_b = adopted.get(Slot.B, (None, None))[0]
                    scheduler = SchedulerState(
                        last_success_at=latest_date,
                        last_full_a_at=(
                            adopted[Slot.A][1]
                            if marker_a is not None and marker_a.full_backup is True else None
                        ),
                        last_full_b_at=(
                            adopted[Slot.B][1]
                            if marker_b is not None and marker_b.full_backup is True else None
                        ),
                        last_slot=latest_slot,
                        pending_slot=Slot.B if latest_slot is Slot.A else Slot.A,
                    )
                else:
                    scheduler = SchedulerState(pending_slot=Slot.A)
            else:
                def legacy_time(value: str | None) -> datetime | None:
                    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else None

                last_slot = Slot(legacy_state["last_slot"])
                scheduler = SchedulerState(
                    last_success_at=legacy_time(legacy_state["last_success"]),
                    last_full_a_at=legacy_time(legacy_state["last_full_A"]),
                    last_full_b_at=legacy_time(legacy_state["last_full_B"]),
                    last_slot=last_slot,
                    pending_slot=Slot.B if last_slot is Slot.A else Slot.A,
                )
            initial = PersistentState(scheduler=scheduler)
            self.state_store.save(initial, expected_revision=None)
            self.logger.info(
                "initialized journal after verifying existing generations; next scheduled backup is a full A"
            )
            return "initialized:legacy-state-imported" if legacy_state is not None else "initialized:full-A-pending"
        finally:
            self.lock.release()

    def resolve_transaction(self, transaction_id: str, action: str) -> str:
        """Run an explicitly confirmed operator resolution under the normal lock."""
        self.lock.acquire()
        try:
            self.storage_guard.validate()
            current = self.state_store.load().transaction
            if current is None or current.transaction_id != transaction_id:
                raise TransactionError("transaction ID does not match persisted state")
            if action == "confirm-writer-stopped":
                self.transaction_manager.confirm_writer_stopped(transaction_id)
                return "writer-stopped-confirmed"
            if not self._writer_exit_confirmed(current):
                raise TransactionError("backup writer process group is still active or its exit is unknown")
            return self.transaction_manager.resolve_operator_state(transaction_id, action)
        finally:
            self.lock.release()

    def run_once(self, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("run time must be timezone-aware")
        try:
            self.lock.acquire()
        except LockBusyError:
            return "busy"
        except LockError as exc:
            self.logger.error("cannot acquire runner lock: %s", exc)
            return "error"

        transaction_started = False
        writer_stopped = True
        self._pending_storage_warning = False
        self._pending_storage_free_bytes = None
        try:
            # Check journal/data consistency before alert bookkeeping: alert
            # delivery must never create a fresh journal over existing backups.
            if self._refuse_missing_journal_with_existing_data():
                self.logger.critical(
                    "host transaction journal is missing while backup data exists; refusing automatic initialization"
                )
                try:
                    self.alerts.operational_alert(
                        "The host transaction journal is missing while backup data exists. Automatic initialization is blocked to protect existing generations.",
                        now,
                    )
                except Exception:
                    self.logger.exception("could not deliver missing-journal operator alert")
                return "needs-operator:state-missing"
            # If the SSD cannot be validated, still report backup age and
            # materially overdue quarterly full refreshes. When it is available,
            # daily_alert combines all due maintenance warnings into one message.
            try:
                self.storage_guard.validate()
            except Exception:
                if self.state_store.has_persisted_state():
                    try:
                        self.alerts.backup_age_alert(now)
                    except Exception:
                        self.logger.exception("could not evaluate or deliver the overdue-backup warning")
                raise
            ensure_directory(self.config.storage_mountpoint, self.config.backup_root)
            interrupted = self._recover_interrupted_preparing()
            if interrupted == "writer-still-running":
                return "writer-still-running"
            inplace_recovery = self.inplace_updater.recover()
            if inplace_recovery == "writer-still-running":
                return "writer-still-running"
            if inplace_recovery == "needs-operator":
                self.alerts.operational_alert(
                    "An in-place A/B backup transaction needs operator resolution. The protected recovery generation has been preserved.",
                    now,
                )
                return "needs-operator"
            if inplace_recovery == "committed":
                try:
                    self.retry_state.clear()
                except RetryStateError:
                    self.logger.exception("in-place backup recovered, but retry state could not be cleared")
                self._complete_latest_settings_audit(
                    self.inplace_updater.last_committed_marker,
                    self.inplace_updater.last_settings_inventory,
                    self.inplace_updater.last_settings_inventory_error,
                    now=now,
                )
                return "recovered:in-place-commit"
            recovery = self.transaction_manager.recover()
            if recovery != "idle":
                self.logger.info("recovery completed: %s", recovery)
                if recovery == "committed":
                    try:
                        self.retry_state.clear()
                    except RetryStateError:
                        self.logger.exception("transaction recovered, but retry state could not be cleared")
                    self._complete_pending_settings_audit(now)
                return f"recovered:{recovery}"

            if not self._complete_pending_settings_audit(now):
                self.logger.error("supplemental settings audit remains pending; backup scheduling will continue")
                try:
                    self.alerts.operational_alert(
                        "The supplemental settings audit remains pending. Encrypted backup scheduling continues.",
                        now,
                    )
                except Exception:
                    self.logger.exception("could not deliver settings-audit-pending alert")

            if not self.notifications_configured:
                self.logger.error("email and iPhone push are not both configured; backup scheduling will continue")
                try:
                    self.alerts.operational_alert(
                        "Backup notifications are not fully configured. Check email and iPhone push settings.",
                        now,
                    )
                except Exception:
                    self.logger.exception("could not deliver notifications-not-configured alert")

            state = self.state_store.load()
            free = available_bytes(self.config.storage_mountpoint)
            storage = assess_storage(free, state, now, self.config.timezone_name, min_free_bytes=self.config.min_free_bytes, alert_free_bytes=self.config.alert_free_bytes)
            try:
                alert_results = self.alerts.daily_alert(free, now)
            except Exception:
                # Alert state or delivery failures must never block a safe backup.
                self.logger.exception("maintenance alert evaluation failed; backup scheduling continues")
                alert_results = []
            for channel_result in alert_results:
                if not channel_result.delivered:
                    self.logger.error("alert delivery failed for channel %s", channel_result.channel)
            if not storage.proceed:
                self.logger.warning("backup postponed: %s", storage.reason)
                return "postponed-low-space"

            try:
                retry_state = self.retry_state.load()
            except RetryStateError as exc:
                self.logger.critical("retry state is corrupt or unsafe: %s", exc)
                try:
                    self.alerts.operational_alert(
                        "The backup retry state is corrupt or unsafe. Operator attention is required.",
                        now,
                    )
                except Exception:
                    self.logger.exception("could not deliver retry-state operator alert")
                return "needs-operator:retry-state"
            if (
                retry_state.last_failure_at is not None
                and state.scheduler.last_success_at is not None
                and state.scheduler.last_success_at >= retry_state.last_failure_at
            ):
                try:
                    self.retry_state.clear()
                except RetryStateError:
                    self.logger.exception("could not clear stale retry state after a successful backup")
                retry_state = RetryState()
            if retry_state.next_retry_at is not None and now < retry_state.next_retry_at:
                if retry_state.attempts >= 3:
                    try:
                        self.alerts.operational_alert(
                            f"Repeated backup failures ({retry_state.attempts} attempts). "
                            f"Last error: {retry_state.last_error or 'unknown'}. "
                            f"Next retry is scheduled for {retry_state.next_retry_at.isoformat()}.",
                            now,
                        )
                    except Exception:
                        self.logger.exception("could not deliver repeated-failure warning")
                self.logger.warning(
                    "backup retry backoff active until %s after %s failed attempts",
                    retry_state.next_retry_at.isoformat(),
                    retry_state.attempts,
                )
                return "retry-backoff"

            plan = plan_next_backup(state.scheduler, now)
            if not plan.due:
                return "not-due"
            self._update_pending_slot(plan.slot)

            device = self.discovery.discover()
            if device is None:
                self.logger.info("paired iPhone is not currently discoverable; slot remains pending")
                return "device-unavailable"
            if device.udid.casefold() != self.config.device_udid.casefold():
                raise DeviceDiscoveryError("Bonjour returned an unexpected device identity")
            result = self.inplace_updater.run(
                slot=plan.slot.value,
                device=device,
                now=now,
                full_requested=plan.full,
            )
            if result.startswith("backup-complete:"):
                try:
                    self.retry_state.clear()
                except RetryStateError:
                    self.logger.exception("backup committed, but retry state could not be cleared")
                self._complete_latest_settings_audit(
                    self.inplace_updater.last_committed_marker,
                    self.inplace_updater.last_settings_inventory,
                    self.inplace_updater.last_settings_inventory_error,
                )
            return result

        except ShutdownIncompleteError as exc:
            writer_stopped = False
            self.logger.critical("backup writer shutdown could not be proven; in-place target remains unavailable: %s", exc)
            try:
                self.alerts.operational_alert(
                    f"Backup writer shutdown could not be confirmed; the target slot remains unavailable: {exc}",
                    now,
                )
            except Exception:
                self.logger.exception("could not deliver writer-shutdown operator alert")
            return "needs-operator:writer-shutdown"
        except InPlaceError as exc:
            self.logger.critical("in-place A/B update requires recovery or operator attention: %s", exc)
            try:
                self.alerts.operational_alert(
                    f"In-place A/B backup update requires attention: {exc}",
                    now,
                )
            except Exception:
                self.logger.exception("could not deliver in-place recovery alert")
            return "needs-operator"
        except NeedsOperatorError as exc:
            self.logger.critical("transaction requires operator resolution: %s", exc)
            try:
                self.alerts.operational_alert(
                    f"Backup transaction requires operator resolution: {exc}",
                    now,
                )
            except Exception:
                self.logger.exception("could not deliver needs-operator alert")
            return "needs-operator"
        except DeviceDiscoveryError as exc:
            self.logger.warning("paired iPhone discovery failed: %s", exc)
            return "device-unavailable"
        except AdoptionError as exc:
            self.logger.error("existing generation could not be adopted: %s", exc)
            return "legacy-adoption-failed"
        except (BackupToolError, VerificationError, TransactionError, StorageIdentityError, StorageOperationError) as exc:
            if self._committed_transaction_needs_recovery():
                self.logger.exception("backup committed; transaction retirement/recovery remains pending")
                return "backup-committed-retirement-pending"
            if transaction_started and writer_stopped:
                try:
                    self._abort_preparing_if_safe(writer_stopped)
                except Exception as cleanup_error:
                    self.logger.critical("staging cleanup failed; transaction preserved: %s", cleanup_error)
            self.logger.error("backup attempt failed: %s", exc)
            if not isinstance(exc, (LowSpaceError, StorageIdentityError)):
                try:
                    retry = self.retry_state.record_failure(
                        now,
                        str(exc),
                        failure_class=type(exc).__name__,
                    )
                    if retry.attempts >= 3:
                        self.alerts.operational_alert(
                            f"Repeated backup failures ({retry.attempts} attempts). "
                            f"Last error: {retry.last_error or 'unknown'}. "
                            f"Next retry: {retry.next_retry_at.isoformat() if retry.next_retry_at else 'next timer run'}.",
                            now,
                        )
                except Exception:
                    self.logger.exception("could not persist backup failure backoff")
            return "failed"
        except Exception:
            if self._committed_transaction_needs_recovery():
                self.logger.exception("backup committed; transaction retirement/recovery remains pending")
                return "backup-committed-retirement-pending"
            if transaction_started and writer_stopped:
                try:
                    self._abort_preparing_if_safe(writer_stopped)
                except Exception as cleanup_error:
                    self.logger.critical("staging cleanup failed; transaction preserved: %s", cleanup_error)
            self.logger.exception("unexpected backup runner failure")
            try:
                retry = self.retry_state.record_failure(
                    now,
                    "unexpected runner failure",
                    failure_class="unexpected-runner-error",
                )
                if retry.attempts >= 3:
                    self.alerts.operational_alert(
                        f"Repeated unexpected backup runner failures ({retry.attempts} attempts). "
                        f"Last error: {retry.last_error or 'unknown'}.",
                        now,
                    )
            except Exception:
                self.logger.exception("could not persist unexpected runner failure backoff")
            return "error"
        finally:
            self._flush_pending_storage_warning(now, writer_stopped=writer_stopped)
            self.lock.release()

"""Single-run orchestration for discovery, staging, verification and A/B commit."""
from __future__ import annotations

import importlib.metadata
import logging
import os
import stat
from datetime import datetime, timezone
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
from .models import VerificationEvidence, VerificationLevel, PersistentState, SchedulerState, Slot, TransactionPhase, TransactionRecord, WriterState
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
from .verification import EncryptedBackupVerifier, VerificationConfig, VerificationError, has_payload_audit_evidence
from .working_copy import WorkingCopyBuilder, WorkingCopyError


class BackupRunner:
    def __init__(self, config: BackupConfig, *, logger: logging.Logger | None = None):
        self.config = config
        self.logger = logger or logging.getLogger("iphone_backup")
        self.storage_guard = StorageGuard(config.storage_mountpoint, config.filesystem_uuid)
        self.state_store = StateStore(config.state_directory / "state.json")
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
        self.working_copy = WorkingCopyBuilder(
            config.backup_root,
            config.storage_mountpoint,
            min_free_bytes=config.min_free_bytes,
            free_space_probe=self._validated_free_space,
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
            alert_on_fallback_warning=self._send_fallback_alert,
        )

    def _send_fallback_alert(self, message: str) -> None:
        try:
            self.alerts.fallback_warning_alert(message, datetime.now(timezone.utc))
        except Exception:
            self.logger.exception("could not deliver fallback-warning alert")

    def _validated_free_space(self, path: Path, now: datetime | None = None) -> int:
        """Revalidate SSD identity and send a throttled warning if transfer space is low."""
        self.storage_guard.validate()
        validate_backup_path = getattr(self.storage_guard, "validate_path_on_mount", None)
        if callable(validate_backup_path):
            validate_backup_path(self.config.backup_root)
        free = available_bytes(path)
        if free < self.config.alert_free_bytes:
            try:
                self.alerts.storage_alert(free, now or datetime.now(timezone.utc))
            except Exception:
                # A notification failure must not mask the reserve check that
                # will stop the writer before it consumes the protected space.
                self.logger.exception("could not send low-space warning during backup transfer")
        return free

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

    def _write_completion_marker(
        self, backup_dir: Path, device_udid: str, now: datetime, manifest_sha256: str
    ) -> None:
        """Write the receipt proving this backup was produced by a writer that exited cleanly."""
        import json
        marker_path = backup_dir / ".backup-complete.json"
        payload = {
            "schema": 1,
            "writer_exit": 0,
            "backup_udid": device_udid,
            "finished_at": now.astimezone(timezone.utc).isoformat(),
            "manifest_sha256": manifest_sha256,
        }
        tmp_name = f".backup-complete.json.tmp.{uuid4().hex}"
        marker_name = ".backup-complete.json"
        data = json.dumps(payload).encode("utf-8")
        dir_fd = -1
        fd = -1
        try:
            dir_fd = os.open(
                backup_dir,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write while publishing completion receipt")
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.replace(tmp_name, marker_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        except OSError as exc:
            if dir_fd >= 0:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
            raise BackupToolError(f"could not write completion receipt: {exc}") from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if dir_fd >= 0:
                os.close(dir_fd)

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
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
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

    def _complete_pending_settings_audit(self) -> bool:
        """Complete a settings audit or durably record why its supplemental scan was incomplete."""
        pending = self.state_store.load().pending_settings_audit
        if pending is None:
            return True

        def clear(state: PersistentState) -> PersistentState:
            current = state.pending_settings_audit
            if current is None:
                return state
            if current.generation_uuid != pending.generation_uuid:
                raise SettingsAuditError("pending settings audit identity changed during completion")
            return PersistentState(
                revision=state.revision,
                scheduler=state.scheduler,
                transaction=state.transaction,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=None,
                last_fallback_warning=state.last_fallback_warning,
            )

        try:
            existing = self.settings_audit.record_for_generation(pending.generation_uuid)
            if existing is not None:
                if existing.get("status", "complete") == "incomplete":
                    self.state_store.update(clear)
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
                self.state_store.update(clear)
                return True

            active_path = Path(pending.active_path)
            marker = read_marker(active_path)
            if marker.generation_uuid != pending.generation_uuid:
                raise SettingsAuditError("pending audit generation no longer matches the active backup")
            if marker.device_udid.casefold() != pending.device_udid.casefold():
                raise SettingsAuditError("pending audit device identity does not match the active backup")
            inventory = self.settings_inventory.inventory(active_path, pending.device_udid)
        except SettingsInventoryError as exc:
            try:
                self.settings_audit.capture_failure(
                    generation_uuid=pending.generation_uuid,
                    slot=marker.slot.value,
                    captured_at=pending.captured_at,
                    error_type=type(exc).__name__,
                )
                self.state_store.update(clear)
            except (SettingsAuditError, StateStoreError):
                self.logger.exception(
                    "could not record incomplete settings audit for generation %s",
                    pending.generation_uuid,
                )
                return False
            self.logger.error(
                "settings audit for committed generation %s is incomplete (%s); the encrypted backup remains committed and later backups may proceed",
                pending.generation_uuid,
                type(exc).__name__,
            )
            return True
        except (GenerationError, SettingsAuditError, StateStoreError):
            self.logger.exception(
                "settings audit remains pending for committed generation %s",
                pending.generation_uuid,
            )
            return False

        try:
            changes = self.settings_audit.capture(
                inventory,
                generation_uuid=pending.generation_uuid,
                captured_at=pending.captured_at,
            )
            self.state_store.update(clear)
            self.logger.info(
                "settings audit completed for generation %s: %s identifiable artifacts, %s changes",
                pending.generation_uuid, len(inventory), len(changes),
            )
            return True
        except (SettingsAuditError, StateStoreError):
            self.logger.exception(
                "settings audit remains pending for committed generation %s",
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

            adopted_markers = {}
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
                adopted_markers[slot] = self.adopter.adopt(
                    device_path,
                    slot=slot,
                    device_udid=self.config.device_udid,
                )

            legacy_state = self.state_store.archive_legacy_state() if has_legacy_state else None
            if legacy_state is None:
                if adopted_markers:
                    latest_slot = max(
                        adopted_markers,
                        key=lambda item: adopted_markers[item].created_at,
                    )
                    next_slot = Slot.B if latest_slot is Slot.A else Slot.A
                    marker_a = adopted_markers.get(Slot.A)
                    marker_b = adopted_markers.get(Slot.B)
                    scheduler = SchedulerState(
                        last_slot=latest_slot,
                        last_full_a_at=(
                            marker_a.created_at
                            if marker_a is not None and marker_a.full_backup is True
                            else None
                        ),
                        last_full_b_at=(
                            marker_b.created_at
                            if marker_b is not None and marker_b.full_backup is True
                            else None
                        ),
                        pending_slot=next_slot,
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
                "initialized journal after verifying existing generations; next scheduled slot is %s",
                scheduler.pending_slot.value if scheduler.pending_slot else "unspecified"
            )
            if legacy_state is not None:
                return "initialized:legacy-state-imported"
            return "initialized:full-A-pending" if not adopted_markers else f"initialized:next-slot-{scheduler.pending_slot.value}-pending"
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
        try:
            # Check journal/data consistency before alert bookkeeping: alert
            # delivery must never create a fresh journal over existing backups.
            if self._refuse_missing_journal_with_existing_data():
                self.logger.critical(
                    "host transaction journal is missing while backup data exists; refusing automatic initialization"
                )
                return "needs-operator:state-missing"
            # Full-backup age is independent of SSD availability. Deliver this
            # warning before storage validation so a missing/disconnected disk
            # cannot suppress the overdue-refresh alert.
            if self.state_store.has_persisted_state():
                try:
                    self.alerts.full_backup_age_alert(now)
                    self.alerts.no_verified_backup_alert(now)
                except Exception:
                    self.logger.exception("could not evaluate or deliver backup-age alerts")
            self.storage_guard.validate()
            ensure_directory(self.config.storage_mountpoint, self.config.backup_root)
            interrupted = self._recover_interrupted_preparing()
            if interrupted == "writer-still-running":
                return "writer-still-running"
            recovery = self.transaction_manager.recover()
            if recovery != "idle":
                self.logger.info("recovery completed: %s", recovery)
                if recovery == "committed" and not self._complete_pending_settings_audit():
                    return "recovered:settings-audit-pending"
                return f"recovered:{recovery}"

            if not self._complete_pending_settings_audit():
                return "settings-audit-pending"

            if not self.notifications_configured:
                self.logger.error("both email and iPhone push alert channels must be configured before backups can run")
                return "notifications-not-configured"

            state = self.state_store.load()
            free = available_bytes(self.config.storage_mountpoint)
            storage = assess_storage(free, state, now, self.config.timezone_name, min_free_bytes=self.config.min_free_bytes, alert_free_bytes=self.config.alert_free_bytes)
            alert_results = self.alerts.daily_alert(free, now)
            for channel_result in alert_results:
                if not channel_result.delivered:
                    self.logger.error("alert delivery failed for channel %s", channel_result.channel)
            state = self.state_store.load()
            tx = state.transaction
            if tx is not None and tx.phase is TransactionPhase.NEEDS_OPERATOR:
                self.alerts.send_typed_alert("needs_operator", __import__("iphone_backup.notifications", fromlist=["Notification"]).Notification(
                    "iPhone backup needs operator action",
                    f"Transaction {tx.transaction_id} requires operator attention: {tx.recovery_note or 'reason unavailable'}.",
                    5,
                ), now)
            if state.pending_settings_audit is not None and now - state.pending_settings_audit.captured_at > timedelta(hours=24):
                self.alerts.send_typed_alert("settings_audit_pending", __import__("iphone_backup.notifications", fromlist=["Notification"]).Notification(
                    "iPhone backup settings audit is pending",
                    f"Settings audit for generation {state.pending_settings_audit.generation_uuid} has been pending for more than 24 hours.",
                    4,
                ), now)
            if not self.notifications_configured:
                self.alerts.send_typed_alert("notifications_missing", __import__("iphone_backup.notifications", fromlist=["Notification"]).Notification(
                    "iPhone backup notifications are not configured",
                    "Configure both email and iPhone push channels to receive backup safety alerts.",
                    4,
                ), now)
            if state.scheduler.attempt_failure_count >= self.config.retry_backoff_alert_after:
                self.alerts.send_typed_alert("repeated_failure", __import__("iphone_backup.notifications", fromlist=["Notification"]).Notification(
                    "Repeated iPhone backup attempts need attention",
                    f"{state.scheduler.attempt_failure_count} consecutive attempts have been postponed or unsuccessful. Last reason: {state.scheduler.last_attempt_failure_reason or 'unknown'}.",
                    4,
                ), now)
            if not storage.proceed:
                self.logger.warning("backup postponed: %s", storage.reason)
                return "postponed-low-space"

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
            device_udid = self.config.device_udid

            slot_root = self.config.backup_root / f"Backup-{plan.slot.value}"
            ensure_directory(self.config.backup_root, slot_root)
            active_path = resolve_device_backup_path(
                self.config.backup_root, slot_root, device.udid
            )
            device_directory_name = active_path.name
            previous_uuid = None
            previous_full_backup = None
            if self._path_exists(active_path):
                try:
                    previous_marker = self.adopter.adopt(
                        active_path,
                        slot=plan.slot,
                        device_udid=device_udid,
                    )
                except AdoptionError as exc:
                    self.logger.warning("target predecessor in slot %s is damaged; a full replacement will be staged: %s", plan.slot.value, exc)
                else:
                    previous_uuid = previous_marker.generation_uuid
                    previous_full_backup = previous_marker.full_backup

            # An adopted legacy generation with unknown full/incremental lineage
            # is not a safe incremental base; force a full replacement.
            full = plan.full or previous_uuid is None or previous_full_backup is None
            transaction_id = str(uuid4())
            candidate_uuid = str(uuid4())
            candidate_parent = self.config.backup_root / ".staging" / transaction_id
            candidate_path = candidate_parent / device_directory_name
            rollback_path = self.config.backup_root / ".rollback" / transaction_id / device_directory_name
            rejected_path = self.config.backup_root / ".rejected" / transaction_id / device_directory_name
            quarantine_path = self.config.backup_root / ".quarantine" / transaction_id / device_directory_name

            tx = TransactionRecord(
                transaction_id=transaction_id,
                slot=plan.slot,
                phase=TransactionPhase.PREPARING,
                candidate_path=str(candidate_path),
                active_path=str(active_path),
                rollback_path=str(rollback_path),
                rejected_path=str(rejected_path),
                quarantine_path=str(quarantine_path),
                candidate_uuid=candidate_uuid,
                device_udid=device_udid,
                full_backup=full,
                previous_uuid=previous_uuid,
            )
            self.transaction_manager.begin_preparing(tx)
            transaction_started = True
            ensure_directory(self.config.backup_root, candidate_parent)

            if not full:
                self.working_copy.build(active_path, candidate_path)

            # Validate the candidate directory before inspecting or removing an inherited receipt.
            if candidate_path.is_symlink():
                raise BackupToolError("candidate backup path is a symlink")
            if candidate_path.exists() and not candidate_path.is_dir():
                raise BackupToolError("candidate backup path is not a real directory")

            # A full backup has no candidate directory yet; in that case there
            # cannot be an inherited receipt to unlink. Incremental working copies
            # already exist and are cleaned through a pinned directory descriptor.
            if candidate_path.exists():
                dir_fd = -1
                try:
                    dir_fd = os.open(
                        candidate_path,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    )
                    opened = os.fstat(dir_fd)
                    candidate_info = candidate_path.lstat()
                    if (opened.st_dev, opened.st_ino) != (candidate_info.st_dev, candidate_info.st_ino):
                        raise BackupToolError("candidate directory identity changed before inherited receipt cleanup")
                    try:
                        inherited_info = os.stat(".backup-complete.json", dir_fd=dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        inherited_info = None
                    if inherited_info is not None:
                        if not stat.S_ISREG(inherited_info.st_mode):
                            raise BackupToolError("inherited completion receipt is not a regular file")
                        if inherited_info.st_nlink != 1:
                            raise BackupToolError("inherited completion receipt must be a single-link file")
                        os.unlink(".backup-complete.json", dir_fd=dir_fd)
                except BackupToolError:
                    raise
                except OSError as exc:
                    raise BackupToolError(f"could not remove inherited completion receipt: {exc}") from exc
                finally:
                    if dir_fd >= 0:
                        os.close(dir_fd)

            tool_config = BackupToolConfig(
                executable=self.config.pymobiledevice3,
                device_udid=device_directory_name,
                mobdev2_host=device.host,
                timeout_seconds=self.config.backup_timeout_seconds,
                space_check_interval_seconds=self.config.space_check_interval_seconds,
                graceful_stop_seconds=self.config.graceful_stop_seconds,
                terminate_seconds=self.config.terminate_seconds,
                kill_reap_seconds=self.config.kill_reap_seconds,
                min_free_bytes=self.config.min_free_bytes,
            )
            backup_tool = PymobiledeviceBackupTool(
                tool_config,
                free_space_probe=lambda path: self._validated_free_space(path, now),
                on_started=lambda pgid: self.transaction_manager.mark_writer_running(
                    transaction_id, pgid
                ),
                on_stopped=lambda: self.transaction_manager.mark_writer_stopped(transaction_id),
            )
            info_signature_before = self._info_plist_signature(candidate_path)
            self.transaction_manager.mark_writer_starting(transaction_id)
            writer_stopped = False
            try:
                backup_tool.run(candidate_parent, full=full, storage_mount=self.config.storage_mountpoint)
                writer_stopped = True
                self.storage_guard.validate()
                info_signature_after = self._info_plist_signature(candidate_path)
                if info_signature_after is None or info_signature_after == info_signature_before:
                    raise BackupToolError(
                        "pymobiledevice3 returned without updating Info.plist; no completed backup attempt was evidenced"
                    )
            except ShutdownIncompleteError:
                writer_stopped = False
                raise
            except BackupToolError:
                # Assumption: BackupToolError is raised by PymobiledeviceBackupTool.run only
                # after the writer process has exited (see backup_tool.py).
                writer_stopped = True
                raise

            if candidate_path.is_symlink() or not candidate_path.is_dir():
                raise BackupToolError("pymobiledevice3 completed without producing the expected device backup directory")

            pre_receipt_evidence = self.verifier.verify_candidate(candidate_path, device_udid)
            if (
                not isinstance(pre_receipt_evidence, VerificationEvidence)
                or not has_payload_audit_evidence(pre_receipt_evidence)
            ):
                raise VerificationError("candidate did not pass the required PAYLOAD_AUDIT before receipt publication")

            manifest_db = candidate_path / "Manifest.db"
            import hashlib
            manifest_fd = -1
            manifest_hasher = hashlib.sha256()
            try:
                manifest_fd = os.open(
                    manifest_db,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
                )
                manifest_info = os.fstat(manifest_fd)
                if not stat.S_ISREG(manifest_info.st_mode):
                    raise BackupToolError("Manifest.db is not a regular file")
                if manifest_info.st_nlink != 1:
                    raise BackupToolError("Manifest.db must be a single-link file")
                while True:
                    try:
                        piece = os.read(manifest_fd, 1024 * 1024)
                    except BlockingIOError as exc:
                        raise BackupToolError("unexpected EAGAIN reading Manifest.db") from exc
                    except InterruptedError:
                        continue
                    if not piece:
                        break
                    manifest_hasher.update(piece)
                manifest_digest = manifest_hasher.hexdigest()
            except OSError as exc:
                raise BackupToolError(f"cannot read Manifest.db for receipt: {exc}") from exc
            finally:
                if manifest_fd >= 0:
                    os.close(manifest_fd)

            self._write_completion_marker(
                candidate_path, device_udid, datetime.now(timezone.utc), manifest_digest
            )

            # The strict verifier is authoritative after the receipt is published.
            evidence = self.verifier.verify(candidate_path, device_udid)
            if pre_receipt_evidence.file_count is None or evidence.file_count is None:
                raise BackupToolError("verification evidence is missing file_count")
            if (
                not isinstance(evidence, VerificationEvidence)
                or not has_payload_audit_evidence(evidence)
                or evidence.file_count != pre_receipt_evidence.file_count
            ):
                raise VerificationError("candidate did not retain PAYLOAD_AUDIT evidence after receipt publication")
            marker = GenerationMarker(
                generation_uuid=candidate_uuid,
                transaction_id=transaction_id,
                slot=plan.slot,
                device_udid=device_udid,
                backup_format="mobilebackup2",
                tool_version=self._tool_version(),
                created_at=now.astimezone(timezone.utc),
                full_backup=full,
                parent_uuid=previous_uuid if not full else None,
                verification=evidence,
            )
            write_marker(candidate_path, marker)
            self.transaction_manager.register_candidate(tx)
            result = self.transaction_manager.promote()
            if result == "rolled_back":
                self.logger.error(
                    "backup attempt failed; the previous generation was restored: slot=%s device=%s",
                    plan.slot.value,
                    device_udid,
                )
                return "backup-failed:rolled-back"
            self.logger.info(
                "backup committed: slot=%s mode=%s device=%s host=%s",
                plan.slot.value,
                "full" if full else "incremental",
                device_udid,
                device.host,
            )
            if not self._complete_pending_settings_audit():
                return "backup-complete:settings-audit-pending"
            return f"backup-complete:{plan.slot.value}:{'full' if full else 'incremental'}:{result}"

        except ShutdownIncompleteError as exc:
            self.logger.critical("backup writer shutdown could not be proven; staging preserved: %s", exc)
            return "needs-operator:writer-shutdown"
        except NeedsOperatorError as exc:
            self.logger.critical("transaction requires operator resolution: %s", exc)
            return "needs-operator"
        except DeviceDiscoveryError as exc:
            self.logger.warning("paired iPhone discovery failed: %s", exc)
            return "device-unavailable"
        except AdoptionError as exc:
            self.logger.error("existing generation could not be adopted: %s", exc)
            return "legacy-adoption-failed"
        except (BackupToolError, WorkingCopyError, VerificationError, TransactionError, StorageIdentityError, StorageOperationError) as exc:
            if self._committed_transaction_needs_recovery():
                self.logger.exception("backup committed; transaction retirement/recovery remains pending")
                return "backup-committed-retirement-pending"
            if transaction_started and writer_stopped:
                try:
                    self._abort_preparing_if_safe(writer_stopped)
                except Exception as cleanup_error:
                    self.logger.critical("staging cleanup failed; transaction preserved: %s", cleanup_error)
            self.logger.error("backup attempt failed: %s", exc)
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
            return "error"
        finally:
            self.lock.release()

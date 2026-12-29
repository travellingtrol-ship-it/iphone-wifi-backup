"""Single-run orchestration for discovery, in-place writing, verification and A/B commit."""
from __future__ import annotations

import importlib.metadata
import logging
import os
import shutil
import stat
from datetime import datetime, timezone, timedelta, time
from zoneinfo import ZoneInfo
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from .adoption import AdoptionError, LegacyGenerationAdopter
from .alerts import AlertService
from .backup_tool import (
    BackupToolConfig,
    BackupToolError,
    LowSpaceError,
    LowBatteryError,
    PymobiledeviceBackupTool,
    ShutdownIncompleteError,
)
from .config import BackupConfig
from .battery import BatteryReadError, BatteryState, DeviceBatteryStates, device_batteries_floor_ok, read_device_batteries, read_laptop_battery
from .device_discovery import BonjourDeviceDiscovery, DeviceDiscoveryError
from .errors import classify_error
from .generation import GenerationError, GenerationMarker, read_marker, write_marker
from .locking import ExclusiveRunLock, LockBusyError, LockError
from .models import VerificationEvidence, VerificationLevel, PersistentState, SchedulerState, Slot, TransactionPhase, TransactionRecord, WriterState
from .monitor import assess_storage
from .notifications import (
    EmailNotifier,
    NotificationDispatcher,
    NtfyNotifier,
    SecretToolTokenProvider,
    Notification,
)
from .scheduler import SchedulerPolicy, full_refresh_due, plan_next_backup, set_pending_slot
from .settings_audit import SettingsAudit, SettingsAuditError
from .settings_inventory import PyiosbackupSettingsInventory, SettingsInventoryError
from .state_store import StateStore, StateStoreError
from .retry_policy import retry_backoff_for_config
from .storage import (
    StorageGuard, StorageIdentityError, StorageOperationError, available_bytes,
    durable_rename, ensure_directory, resolve_device_backup_path, safe_remove_tree,
)
from .transaction import NeedsOperatorError, TransactionError, TransactionManager, current_boot_id
from .verification import EncryptedBackupVerifier, VerificationConfig, VerificationError, has_payload_audit_evidence


@dataclass(frozen=True)
class RunnerDependencies:
    storage_guard: object
    state_store: object
    lock: object
    verifier: object
    settings_inventory: object
    settings_audit: object
    discovery: object
    adopter: object
    dispatcher: object
    alerts: object
    transaction_manager: object


@dataclass
class _RunContext:
    now: datetime
    transaction_started: bool = False
    writer_stopped: bool = True
    state: PersistentState | None = None
    storage: Any | None = None
    plan: Any | None = None
    accepted_slots: set[Slot] | None = None
    bootstrap: bool = False
    full_scheduled: bool = False
    scheduled_start: datetime | None = None
    prewarning_only: bool = False
    device: Any | None = None
    device_udid: str | None = None


@dataclass(frozen=True)
class _PreparedInPlaceTransaction:
    plan: Any
    device: Any
    device_udid: str
    active_path: Path
    device_directory_name: str
    previous_uuid: str | None
    full: bool
    transaction_id: str
    candidate_uuid: str
    candidate_parent: Path
    candidate_path: Path
    tx: TransactionRecord


class BackupRunner:
    def __init__(
        self,
        config: BackupConfig,
        *,
        dependencies: RunnerDependencies | None = None,
        logger: logging.Logger | None = None,
    ):
        self.config = config
        self.logger = logger or logging.getLogger("iphone_backup")
        self._pending_storage_alert = False
        self._pending_storage_free: int | None = None
        self._writer_active = False
        self._slot_file_handler = None
        self._slot_file_handler_stream = None
        if dependencies is None:
            # Keep construction at module scope so existing tests and callers
            # can replace collaborators through the established monkeypatches.
            self.storage_guard = StorageGuard(config.storage_mountpoint, config.filesystem_uuid)
            self.lock = ExclusiveRunLock(config.coordinator_lock_path)
            self.state_store = StateStore(config, lock=self.lock)
            self.verifier = EncryptedBackupVerifier(VerificationConfig(
                device_udid=config.device_udid,
                keyring_service=config.keyring_service,
                secret_tool=config.secret_tool,
            ))
            self.settings_inventory = PyiosbackupSettingsInventory(self.verifier)
            self.settings_audit = SettingsAudit(
                config.slot_a_state_directory / "settings-audit"
            )
            self._settings_audit_is_injected = False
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
            self.alerts = AlertService(
                self.state_store,
                self.dispatcher,
                timezone_name=config.timezone_name,
                min_free_bytes=config.min_free_bytes,
                alert_free_bytes=config.alert_free_bytes,
                full_interval_months=config.full_interval_months,
            )
            self.transaction_manager = TransactionManager(
                config.backup_root,
                self.state_store,
                self.storage_guard,
                verification_runner=self.verifier.verify,
                alert_on_fallback_warning=self._send_fallback_alert,
            )
        else:
            self.storage_guard = dependencies.storage_guard
            self.state_store = dependencies.state_store
            self.lock = dependencies.lock
            self.verifier = dependencies.verifier
            self.settings_inventory = dependencies.settings_inventory
            self.settings_audit = dependencies.settings_audit
            self._settings_audit_is_injected = True
            self.discovery = dependencies.discovery
            self.adopter = dependencies.adopter
            self.dispatcher = dependencies.dispatcher
            self.alerts = dependencies.alerts
            self.transaction_manager = dependencies.transaction_manager
        self.notifications_configured = bool(
            config.notifications.email_sender
            and config.notifications.email_recipient
            and config.notifications.ntfy_server
            and config.notifications.ntfy_topic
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
            if self._writer_active:
                self._pending_storage_alert = True
                self._pending_storage_free = free
            else:
                try:
                    self.alerts.storage_alert(free, now or datetime.now(timezone.utc))
                except Exception:
                    self.logger.exception("could not send low-space warning")
        return free

    @staticmethod
    def _directory_size(path: Path) -> int:
        total = 0
        if not path.exists() or path.is_symlink():
            return 0
        for root, directories, files in os.walk(path, followlinks=False):
            root_path = Path(root)
            directories[:] = [
                name for name in directories
                if not (root_path / name).is_symlink()
            ]
            for name in files:
                item = root_path / name
                try:
                    info = item.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
        return total

    def _storage_report(
        self, stage: str, *, slot: Slot | None = None, full: bool | None = None,
    ) -> dict[str, int | bool | None]:
        try:
            usage = shutil.disk_usage(self.config.storage_mountpoint)
            sizes = {
                Slot.A: self._directory_size(self.config.slot_a_backup_directory),
                Slot.B: self._directory_size(self.config.slot_b_backup_directory),
            }
            largest = max(sizes.values(), default=0)
            full_estimate = full is not False
            if full_estimate:
                estimated = max(20 * 1024**3, int(largest * 1.5) + 1024**3)
            else:
                estimated = max(1024**3, int(largest * 0.25) + 512 * 1024**2)
            reserve = self.config.min_free_bytes
            fits = usage.free >= reserve + estimated
            self.logger.info(
                "storage %s: capacity=%d free=%d A=%d B=%d estimate=%d reserve=%d fits=%s slot=%s full=%s",
                stage, usage.total, usage.free, sizes[Slot.A], sizes[Slot.B],
                estimated, reserve, fits, slot.value if slot else "unknown",
                full if full is not None else "conservative-full",
            )
            return {
                "capacity_bytes": usage.total,
                "free_bytes": usage.free,
                "slot_a_bytes": sizes[Slot.A],
                "slot_b_bytes": sizes[Slot.B],
                "estimated_next_operation_bytes": estimated,
                "reserve_bytes": reserve,
                "fits": fits,
            }
        except OSError as exc:
            self.logger.warning("storage accounting unavailable during %s: %s", stage, exc)
            return {
                "capacity_bytes": None, "free_bytes": None,
                "slot_a_bytes": None, "slot_b_bytes": None,
                "estimated_next_operation_bytes": None,
                "reserve_bytes": self.config.min_free_bytes, "fits": False,
            }

    def _scheduler_policy(self) -> SchedulerPolicy:
        return SchedulerPolicy(
            backup_interval=timedelta(days=self.config.backup_interval_days),
            full_interval_months=self.config.full_interval_months,
        )

    def _update_scheduler(self, **changes) -> None:
        self.state_store.update(lambda state: replace(state, scheduler=replace(state.scheduler, **changes)))

    def _accepted_slots(self) -> set[Slot]:
        """Read persisted acceptance evidence for planning; never decrypt on a scheduler tick."""
        accepted: set[Slot] = set()
        for slot in (Slot.A, Slot.B):
            try:
                path = resolve_device_backup_path(
                    self.config.backup_root,
                    self.config.slot_a_backup_directory if slot is Slot.A else self.config.slot_b_backup_directory,
                    self.config.device_udid,
                )
                marker = read_marker(path)
                file_count = marker.verification.file_count
                if (
                    marker.slot is slot
                    and marker.device_udid.casefold() == self.config.device_udid.casefold()
                    and has_payload_audit_evidence(marker.verification)
                    and isinstance(file_count, int)
                    and not isinstance(file_count, bool)
                    and file_count > 0
                    and marker.durability is not None
                ):
                    self.verifier.verify_persisted_acceptance(
                        path,
                        self.config.device_udid,
                        expected_file_count=file_count,
                    )
                    accepted.add(slot)
            except (OSError, GenerationError, StorageOperationError, VerificationError) as exc:
                self.logger.warning(
                    "slot %s is not currently accepted; continuing to inspect its peer: %s",
                    slot.value,
                    exc,
                )
                continue
        return accepted

    def _notify_attempt_failed(self, slot: Slot, reason: str) -> None:
        body = f"Slot {slot.value} remains work in progress; it is not an accepted backup and is not recorded as a failed backup. Reason: {reason}. The other slot's accepted backup is untouched. Remedy: resolve the reported device, storage, or verification issue and retry."
        try:
            results = self.alerts.send_typed_alert(
                "attempt_failed",
                Notification("iPhone backup attempt needs attention", body, 4),
                datetime.now(timezone.utc),
            )
        except Exception:
            self.logger.exception("could not read alert quota state or deliver attempt-failure warning")
            return
        for result in results:
            if not result.delivered:
                self.logger.error("attempt-failed notification delivery failed for %s: %s", result.channel, result.error)

    def _notify_battery_postponed(self, slot: Slot, reason: str) -> None:
        try:
            results = self.alerts.send_typed_alert(
                "battery_low",
                Notification(
                    "iPhone backup postponed: battery low",
                    f"Backup slot {slot.value} remains work in progress. Battery is below the start floor: {reason}. Connect both devices to power or charge them before retrying.",
                    3,
                ),
                datetime.now(timezone.utc),
            )
        except Exception:
            self.logger.exception("could not read alert quota state or deliver battery warning")
            return
        for result in results:
            if not result.delivered:
                self.logger.error("battery notification delivery failed for %s: %s", result.channel, result.error)

    def _record_failure_safely(self, slot: Slot, reason: str) -> None:
        try:
            self._record_attempt_failure(slot, reason)
        except Exception:
            self.logger.exception("could not persist or deliver attempt-failure bookkeeping")

    def _record_attempt_failure(self, slot: Slot, reason: str) -> None:
        scheduler = self.state_store.load().scheduler
        count = scheduler.attempt_failure_count + 1
        delay = retry_backoff_for_config(count, self.config)
        self._update_scheduler(last_attempt_failure_reason=reason, attempt_failure_count=count, attempt_next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=delay))
        if count >= self.config.retry_backoff_alert_after:
            self.alerts.send_typed_alert("repeated_failure", Notification("Repeated iPhone backup attempts need attention", f"Slot {slot.value} has had {count} consecutive postponed or unsuccessful attempts. Last reason: {reason}. The accepted backup in the other slot remains untouched.", 4), datetime.now(timezone.utc))

    def _maybe_send_full_prewarning(
        self, scheduled_start: datetime | None, now: datetime,
        batteries: DeviceBatteryStates,
    ) -> bool:
        if scheduled_start is None:
            return False
        zone = ZoneInfo(self.config.timezone_name)
        seconds_until_full = (scheduled_start - now.astimezone(zone)).total_seconds()
        stage_labels = {6.0: "6h", 3.0: "3h", 0.25: "15m"}
        scheduler = self.state_store.load().scheduler
        eligible = [
            (hours, stage_labels[hours])
            for hours in self.config.full_prewarning_stages_hours
            if 0 < seconds_until_full <= int(hours * 3600)
            and stage_labels[hours] not in scheduler.full_prewarned_stages
        ]
        if not eligible or (
            batteries.laptop.charging is True and batteries.phone.charging is True
        ):
            return False
        _hours, stage = min(eligible, key=lambda item: item[0])
        try:
            results = self.alerts.send_typed_alert(
                f"full_prewarning_{stage}",
                Notification(
                    "Upcoming iPhone full backup",
                    f"The full backup is scheduled within {stage}. Connect both your phone and laptop to power so the transfer can complete without either device dropping below its battery floor.",
                    3,
                ),
                now,
            )
        except Exception:
            self.logger.exception("could not read alert quota state or deliver full-backup prewarning")
            return False
        if results and all(result.delivered for result in results):
            current = self.state_store.load().scheduler
            self._update_scheduler(
                full_prewarned_stages=tuple(dict.fromkeys((*current.full_prewarned_stages, stage)))
            )
            return True
        return False

    def _notify_attempt_deadline(self, slot: Slot, elapsed: timedelta, state: PersistentState) -> bool:
        other = Slot.B if slot is Slot.A else Slot.A
        body = f"Backup attempt in slot {slot.value} has not produced a fully operational backup after {elapsed.total_seconds()/3600:.0f}h. Last reason: {state.scheduler.last_attempt_failure_reason or 'unknown'}. The accepted backup in slot {other.value} is untouched. Remedy: check battery, device availability, storage and runner logs; resolve operator-required transactions."
        try:
            results = self.alerts.send_typed_alert(
                "attempt_deadline",
                Notification("iPhone backup attempt deadline exceeded", body, 4),
                datetime.now(timezone.utc),
            )
        except Exception:
            self.logger.exception("could not read alert quota state or deliver attempt-deadline warning")
            return False
        for result in results:
            if not result.delivered:
                self.logger.error("attempt deadline notification failed for %s: %s", result.channel, result.error)
        return bool(results) and all(result.delivered for result in results)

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
        self, backup_dir: Path, device_udid: str, now: datetime, manifest_sha256: str,
        payload_hashes: dict[str, str] | None = None,
    ) -> None:
        """Write the receipt proving this backup was produced by a writer that exited cleanly."""
        import json
        payload = {
            "schema": 1,
            "writer_exit": 0,
            "backup_udid": device_udid,
            "finished_at": now.astimezone(timezone.utc).isoformat(),
            "manifest_sha256": manifest_sha256,
            "payload_hashes": payload_hashes or {},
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

    def _is_empty_real_directory(self, path: Path) -> bool:
        """Prove a bootstrap target is an empty real directory without following links."""
        directory_fd = -1
        try:
            root_info = self.config.backup_root.lstat()
            before = path.lstat()
            if (
                not stat.S_ISDIR(before.st_mode)
                or stat.S_ISLNK(before.st_mode)
                or before.st_dev != root_info.st_dev
                or os.path.ismount(path)
            ):
                raise NeedsOperatorError("bootstrap target is not a safe directory on the backup filesystem")
            directory_fd = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
            opened = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
            ):
                raise NeedsOperatorError("bootstrap target changed while checking whether it is empty")
            with os.scandir(directory_fd) as entries:
                empty = next(entries, None) is None
            after = path.lstat()
            if (
                not stat.S_ISDIR(after.st_mode)
                or stat.S_ISLNK(after.st_mode)
                or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise NeedsOperatorError("bootstrap target changed during empty-directory check")
            return empty
        except NeedsOperatorError:
            raise
        except OSError as exc:
            raise NeedsOperatorError(
                f"cannot safely determine whether bootstrap target is empty: {exc}"
            ) from exc
        finally:
            if directory_fd >= 0:
                os.close(directory_fd)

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
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise StorageOperationError("backup root must be a real directory")
        allowed_layout_entries = {"A", "B", "Coordinator"}
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if entry.name not in allowed_layout_entries:
                        return True
                    if entry.name in {"A", "B"}:
                        slot_dir = Path(entry.path)
                        for sub in ("Backup", "State", "Logs"):
                            candidate = slot_dir / sub
                            try:
                                if candidate.is_dir() and any(candidate.iterdir()):
                                    return True
                            except OSError as exc:
                                raise StorageOperationError(
                                    f"cannot inspect slot {sub} directory before journal initialization: {exc}"
                                ) from exc
                return False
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
            # An unreadable marker path is ambiguous; preserving target WIP is safer.
            return True

    def _abort_preparing_if_safe(self, writer_stopped: bool) -> None:
        current = self.state_store.load().transaction
        if current is None:
            return
        in_place = current.candidate_path == current.active_path
        precommit_phases = {TransactionPhase.PREPARING}
        if in_place:
            precommit_phases.update({
                TransactionPhase.CANDIDATE_READY,
                TransactionPhase.SWAP_INTENT,
                TransactionPhase.NEW_INSTALLED,
                TransactionPhase.INSTALLED_VERIFIED,
            })
        if current.phase not in precommit_phases:
            return
        if not self._writer_exit_confirmed(current):
            self.logger.critical("preserving PREPARING target WIP because writer exit is not proven")
            return
        if writer_stopped or current.writer_state in (WriterState.NOT_STARTED, WriterState.STOPPED):
            marker = Path(current.candidate_path) / ".iphone-backup-generation.json"
            if self._marker_entry_present(marker):
                if in_place:
                    try:
                        observed = read_marker(Path(current.candidate_path))
                    except GenerationError:
                        # An unreadable marker is ambiguous; retain the journal and
                        # WIP for operator-safe recovery rather than guessing.
                        self.logger.critical(
                            "preserving in-place PREPARING journal because its marker cannot be identified"
                        )
                        return
                    is_candidate_marker = (
                        observed.generation_uuid == current.candidate_uuid
                        and observed.transaction_id == current.transaction_id
                        and observed.slot is current.slot
                    )
                    if not is_candidate_marker and current.writer_state in (
                        WriterState.NOT_STARTED, WriterState.STOPPED
                    ):
                        # The marker is the untouched predecessor, not output from
                        # this attempt. Clear only the journal; keep the directory.
                        self.transaction_manager.abort_preparing(writer_stopped=True)
                        return
                # A marked in-place target has completed its writer and PAYLOAD_AUDIT
                # marker publication. Preserve its PREPARING journal so recovery can
                # revalidate it and finish registration; do not erase its evidence.
                self.logger.critical(
                    "preserving marked PREPARING generation for restartable registration recovery"
                )
                return
            if in_place:
                # An unmarked target remains WIP. Clear only its journal; the next
                # attempt will retry this same slot and the other slot is untouched.
                self.transaction_manager.abort_preparing(writer_stopped=True)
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
            # still exist; preserving target WIP is the only safe decision.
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

    @staticmethod
    def _slot_name_for_audit_path(active_path: str) -> str | None:
        """Derive slot name from an audit active_path (new A/Backup or legacy Backup-A)."""
        parent = Path(active_path).parent
        if parent.name == "Backup":
            candidate = parent.parent.name
        else:
            candidate = parent.name.removeprefix("Backup-")
        return candidate if candidate in {"A", "B"} else None

    def _complete_pending_settings_audit(self) -> bool:
        """Complete a settings audit or durably record why its supplemental scan was incomplete."""
        pending = self.state_store.load().pending_settings_audit
        if pending is None:
            return True

        # A settings audit belongs to the slot that owns the committed
        # generation. Never write its snapshot or audit log into shared state.
        if not self._settings_audit_is_injected:
            slot_name = self._slot_name_for_audit_path(pending.active_path)
            if slot_name not in {"A", "B"}:
                self.logger.error(
                    "cannot determine slot owner for pending settings audit: %s",
                    pending.active_path,
                )
                return False
            slot_state = (
                self.config.slot_a_state_directory
                if slot_name == "A"
                else self.config.slot_b_state_directory
            )
            self.settings_audit = SettingsAudit(slot_state / "settings-audit")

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

        marker = None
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
                    slot=(
                        marker.slot.value if marker is not None
                        else self._slot_name_for_audit_path(pending.active_path)
                    ),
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
        confirm_writer_stopped: bool,
    ) -> str:
        """Explicitly adopt existing A/B generations and bootstrap a fresh journal."""
        try:
            try:
                self.storage_guard.validate()
            except (StorageIdentityError, StorageOperationError) as exc:
                self.logger.warning("storage validation failed before initialization: %s", exc)
                return "postponed-storage"
            with self.state_store.exclusive():
                return self._initialize_state_locked(
                    confirm_device_udid=confirm_device_udid,
                    confirm_backup_root=confirm_backup_root,
                    confirm_writer_stopped=confirm_writer_stopped,
                )
        except StateStoreError as exc:
            cause = exc.__cause__
            if isinstance(cause, LockBusyError):
                return "busy"
            if isinstance(cause, LockError):
                self.logger.error("cannot acquire runner lock: %s", cause)
                return "error"
            raise

    def _initialize_state_locked(
        self, *, confirm_device_udid: str, confirm_backup_root: str,
        confirm_writer_stopped: bool,
    ) -> str:
        """Initialization body; caller already holds the shared coordinator lock."""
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
            if self.state_store.has_persisted_state():
                raise TransactionError(
                    "persisted state already exists; automatic legacy-state migration is refused"
                )

            ensure_directory(self.config.storage_mountpoint, self.config.backup_root)
            allowed_names = {"A", "B", "Coordinator"}
            with os.scandir(self.config.backup_root) as iterator:
                names = {entry.name for entry in iterator}
            unexpected = names - allowed_names
            if unexpected:
                raise TransactionError(
                    "backup root contains transaction or unknown entries; manual reconciliation is required"
                )

            adopted_markers = {}
            for slot in (Slot.A, Slot.B):
                slot_root = (
                    self.config.slot_a_backup_directory
                    if slot is Slot.A
                    else self.config.slot_b_backup_directory
                )
                try:
                    slot_info = slot_root.lstat()
                except FileNotFoundError:
                    continue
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

            if adopted_markers:
                # On equal adopted timestamps, treat B as most recent so A
                # remains next: preserve the Full A -> Full B bootstrap order.
                latest_slot = max(
                    adopted_markers,
                    key=lambda item: (
                        adopted_markers[item].created_at,
                        item is Slot.B,
                    ),
                )
                next_slot = Slot.B if latest_slot is Slot.A else Slot.A
                marker_a = adopted_markers.get(Slot.A)
                marker_b = adopted_markers.get(Slot.B)
                scheduler = SchedulerState(
                    last_success_at=max(marker.created_at for marker in adopted_markers.values()),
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
                    full_a_anchor_at=(
                        marker_a.created_at
                        if marker_a is not None and marker_a.full_backup is True
                        else None
                    ),
                    pending_slot=next_slot,
                )
            else:
                scheduler = SchedulerState(pending_slot=Slot.A)
            initial = PersistentState(scheduler=scheduler)
            self.state_store.save(initial, expected_revision=None)
            self.logger.info(
                "initialized journal after verifying existing generations; next scheduled slot is %s",
                scheduler.pending_slot.value if scheduler.pending_slot else "unspecified"
            )
            return "initialized:full-A-pending" if not adopted_markers else f"initialized:next-slot-{scheduler.pending_slot.value}-pending"
        finally:
            try:
                self._storage_report("after")
            except Exception:
                self.logger.exception("could not write final storage accounting report")

    def resolve_transaction(self, transaction_id: str, action: str) -> str:
        """Run an explicitly confirmed operator resolution under the normal lock."""
        try:
            try:
                self.storage_guard.validate()
            except (StorageIdentityError, StorageOperationError) as exc:
                self.logger.warning("storage validation failed before resolution: %s", exc)
                return "postponed-storage"
            with self.state_store.exclusive():
                return self._resolve_transaction_locked(transaction_id, action)
        except StateStoreError as exc:
            cause = exc.__cause__
            if isinstance(cause, LockBusyError):
                return "busy"
            if isinstance(cause, LockError):
                self.logger.error("cannot acquire runner lock: %s", cause)
                return "error"
            raise

    def _resolve_transaction_locked(self, transaction_id: str, action: str) -> str:
        """Transaction-resolution body; caller holds the shared coordinator lock."""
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

    def _check_state_and_alerts(self, ctx: _RunContext) -> str | None:
        now = ctx.now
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
        self._storage_report("before")
        interrupted = self._recover_interrupted_preparing()
        if interrupted == "writer-still-running":
            return "writer-still-running"
        try:
            recovery = self.transaction_manager.recover()
        except NeedsOperatorError:
            operator_state = self.state_store.load()
            if operator_state.transaction is not None:
                try:
                    self.alerts.send_typed_alert(
                        "needs_operator",
                        Notification(
                            "iPhone backup needs operator action",
                            f"Transaction {operator_state.transaction.transaction_id} requires operator attention: {operator_state.transaction.recovery_note or 'reason unavailable'}.",
                            5,
                        ),
                        now,
                    )
                except Exception:
                    self.logger.exception("could not send needs-operator alert")
            raise
        if recovery != "idle":
            self.logger.info("recovery completed: %s", recovery)
            if recovery == "committed" and not self._complete_pending_settings_audit():
                pending_state = self.state_store.load()
                if pending_state.pending_settings_audit is not None:
                    try:
                        self.alerts.send_typed_alert(
                            "settings_audit_pending",
                            Notification(
                                "iPhone backup settings audit is pending",
                                f"Settings audit for generation {pending_state.pending_settings_audit.generation_uuid} remains incomplete.",
                                4,
                            ),
                            now,
                        )
                    except Exception:
                        self.logger.exception("could not send pending settings-audit alert")
                return "recovered:settings-audit-pending"
            return f"recovered:{recovery}"

        settings_audit_ready = self._complete_pending_settings_audit()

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
            self.alerts.send_typed_alert("needs_operator", Notification(
                "iPhone backup needs operator action",
                f"Transaction {tx.transaction_id} requires operator attention: {tx.recovery_note or 'reason unavailable'}.",
                5,
            ), now)
        if state.pending_settings_audit is not None and now - state.pending_settings_audit.captured_at > timedelta(hours=24):
            self.alerts.send_typed_alert("settings_audit_pending", Notification(
                "iPhone backup settings audit is pending",
                f"Settings audit for generation {state.pending_settings_audit.generation_uuid} has been pending for more than 24 hours.",
                4,
            ), now)
        if not self.notifications_configured:
            self.alerts.send_typed_alert("notifications_missing", Notification(
                "iPhone backup notifications are not configured",
                "Configure both email and iPhone push channels to receive backup safety alerts.",
                4,
            ), now)
        if state.scheduler.attempt_failure_count >= self.config.retry_backoff_alert_after:
            self.alerts.send_typed_alert("repeated_failure", Notification(
                "Repeated iPhone backup attempts need attention",
                f"{state.scheduler.attempt_failure_count} consecutive attempts have been postponed or unsuccessful. Last reason: {state.scheduler.last_attempt_failure_reason or 'unknown'}.",
                4,
            ), now)
        if not settings_audit_ready:
            return "settings-audit-pending"
        if not self.notifications_configured:
            self.logger.error("both email and iPhone push alert channels must be configured before backups can run")
            return "notifications-not-configured"


        ctx.state = state
        ctx.storage = storage
        return None

    def _plan_due_and_gate(self, ctx: _RunContext) -> str | None:
        now = ctx.now
        state = ctx.state
        storage = ctx.storage
        if state is None or storage is None:
            raise RuntimeError("run context has no state or storage assessment")

        # Schedule and time gates are intentionally cheap. A routine five-minute
        # tick, retry backoff, or pre-02:00 tick must not decrypt either backup.
        plan = plan_next_backup(state.scheduler, now, self._scheduler_policy())
        zone = ZoneInfo(self.config.timezone_name)
        due_date = plan.due_at.astimezone(zone).date() if plan.due_at is not None else None
        scheduled_start = (
            datetime.combine(due_date, time(2, 0), tzinfo=zone)
            if due_date is not None else None
        )
        full_a_scheduled = bool(
            scheduled_start is not None
            and full_refresh_due(state.scheduler, Slot.A, scheduled_start, self._scheduler_policy())
        )
        full_b_scheduled = bool(
            scheduled_start is not None
            and full_refresh_due(state.scheduler, Slot.B, scheduled_start, self._scheduler_policy())
        )
        scheduled_full_hint = bool(plan.full or full_a_scheduled or full_b_scheduled)
        prewarning_only = False
        if not plan.due:
            if scheduled_start is None:
                return "not-due"
            seconds_until_full = (scheduled_start - now.astimezone(zone)).total_seconds()
            max_prewarning_seconds = int(max(self.config.full_prewarning_stages_hours) * 3600)
            if scheduled_full_hint and 0 < seconds_until_full <= max_prewarning_seconds:
                prewarning_only = True
                plan = replace(plan, full=True)
                ctx.plan = plan
                ctx.accepted_slots = set()
                ctx.bootstrap = False
                ctx.full_scheduled = scheduled_full_hint
                ctx.scheduled_start = scheduled_start
                ctx.prewarning_only = True
                return None
            if now.astimezone(zone).date() < due_date:
                return "not-due"
            plan = replace(
                plan,
                due=True,
                full=full_refresh_due(state.scheduler, plan.slot, now, self._scheduler_policy()),
            )

        bootstrap_hint = (
            state.scheduler.bootstrap_completed_at is None
            and (
                state.scheduler.last_full_a_at is None
                or state.scheduler.last_full_b_at is None
            )
        )
        # The 02:00 gate precedes retry bookkeeping and any persisted acceptance
        # inspection. The bootstrap schedule itself is sufficient to identify
        # the two initial full generations without decrypting either slot.
        if (
            scheduled_start is not None
            and not bootstrap_hint
            and now.astimezone(zone) < scheduled_start
        ):
            return "not-due"

        if state.scheduler.attempt_started_at is not None:
            elapsed = now - state.scheduler.attempt_started_at
            if elapsed > timedelta(hours=self.config.attempt_deadline_hours):
                warned = state.scheduler.attempt_deadline_warned_at
                if warned is None or now - warned >= timedelta(hours=self.config.attempt_warning_repeat_hours):
                    if self._notify_attempt_deadline(plan.slot, elapsed, state):
                        self._update_scheduler(attempt_deadline_warned_at=now)

        if state.scheduler.attempt_next_retry_at is not None and now < state.scheduler.attempt_next_retry_at:
            return "backoff"
        if not storage.proceed:
            self.logger.warning("backup postponed: %s", storage.reason)
            self._record_failure_safely(state.scheduler.pending_slot or Slot.A, storage.reason)
            return "postponed-low-space"

        # This is persisted-evidence inspection only (marker + receipt +
        # Manifest.db digest + last recorded PAYLOAD_AUDIT count). The write
        # boundary independently performs a fresh R3 peer payload audit.
        accepted_slots = self._accepted_slots()
        bootstrap = state.scheduler.bootstrap_completed_at is None and len(accepted_slots) < 2

        # A periodic refresh may replace the opposite slot's ordinary run
        # only when that opposite slot is independently accepted. The sole
        # missing-peer exception is the initial Full A bootstrap transaction.
        initial_full_a_bootstrap = bool(
            plan.slot is Slot.A
            and plan.full
            and state.scheduler.last_full_a_at is None
            and state.scheduler.last_success_at is None
            and state.scheduler.bootstrap_completed_at is None
            and Slot.A not in accepted_slots
        )
        full_a_allowed = Slot.B in accepted_slots or initial_full_a_bootstrap
        full_b_allowed = Slot.A in accepted_slots
        full_a_active = full_a_scheduled and full_a_allowed
        full_b_active = full_b_scheduled and full_b_allowed
        full_scheduled = bool(plan.full or full_a_active or full_b_active)
        if full_a_active:
            plan = replace(plan, slot=Slot.A, full=True)
        elif full_b_active:
            plan = replace(plan, slot=Slot.B, full=True)
        if full_scheduled:
            plan = replace(plan, full=True)

        self._update_pending_slot(plan.slot)
        ctx.plan = plan
        ctx.accepted_slots = accepted_slots
        ctx.bootstrap = bootstrap
        ctx.full_scheduled = full_scheduled
        ctx.scheduled_start = scheduled_start
        ctx.prewarning_only = prewarning_only
        return None

    def _discover_and_battery_gate(self, ctx: _RunContext) -> str | None:
        now = ctx.now
        plan = ctx.plan
        bootstrap = ctx.bootstrap
        full_scheduled = ctx.full_scheduled
        scheduled_start = ctx.scheduled_start
        prewarning_only = ctx.prewarning_only
        accepted_slots = ctx.accepted_slots or set()
        if plan is None:
            raise RuntimeError("run context has no backup plan")
        device = self.discovery.discover()
        if device is None:
            if full_scheduled and not bootstrap:
                self._maybe_send_full_prewarning(
                    scheduled_start, now,
                    DeviceBatteryStates(read_laptop_battery(), BatteryState(None, None)),
                )
            if prewarning_only:
                return "not-due"
            self._record_failure_safely(plan.slot, "paired iPhone is not currently discoverable")
            return "device-unavailable"
        if device.udid.casefold() != self.config.device_udid.casefold():
            raise DeviceDiscoveryError("Bonjour returned an unexpected device identity")
        device_udid = self.config.device_udid
        try:
            device_batteries = read_device_batteries(device.host, device.udid)
        except BatteryReadError:
            device_batteries = DeviceBatteryStates(read_laptop_battery(), BatteryState(None, None))

        if full_scheduled and not bootstrap:
            self._maybe_send_full_prewarning(scheduled_start, now, device_batteries)
        if prewarning_only:
            return "not-due"

        if device_batteries.laptop.percent is None and device_batteries.laptop.charging is None:
            reason = "laptop battery unreadable"
            self._notify_battery_postponed(plan.slot, reason)
            self._record_failure_safely(plan.slot, reason)
            return "postponed-battery-low"

        if not device_batteries_floor_ok(device_batteries, laptop_floor_percent=self.config.laptop_battery_floor_start_percent, phone_floor_percent=self.config.phone_battery_floor_start_percent):
            reason = f"laptop {device_batteries.laptop.percent}% (charging={device_batteries.laptop.charging}), phone {device_batteries.phone.percent}% (charging={device_batteries.phone.charging})"
            self._notify_battery_postponed(plan.slot, reason)
            self._record_failure_safely(plan.slot, f"battery low: {reason}")
            return "postponed-battery-low"

        if bootstrap:
            bootstrap_slot = Slot.A if Slot.A not in accepted_slots else Slot.B
            plan = replace(plan, slot=bootstrap_slot, full=True, due=True, reason=f"install bootstrap {bootstrap_slot.value}")
            self._update_pending_slot(bootstrap_slot)
        self.transaction_manager.bootstrap_in_progress = bootstrap and plan.slot is Slot.A

        self._update_pending_slot(plan.slot)
        if self.state_store.load().scheduler.attempt_started_at is None:
            self._update_scheduler(attempt_started_at=now)


        ctx.plan = plan
        ctx.bootstrap = bootstrap
        ctx.device = device
        ctx.device_udid = device_udid
        return None

    def _prepare_in_place_transaction(
        self, ctx: _RunContext
    ) -> _PreparedInPlaceTransaction | str:
        now = ctx.now
        plan = ctx.plan
        bootstrap = ctx.bootstrap
        device = ctx.device
        device_udid = ctx.device_udid
        if plan is None or device is None or device_udid is None:
            raise RuntimeError("run context is missing the plan or discovered device")
        slot_root = (
            self.config.slot_a_backup_directory
            if plan.slot is Slot.A
            else self.config.slot_b_backup_directory
        )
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
                self.logger.warning("target predecessor in slot %s is damaged; a full replacement will be written in place: %s", plan.slot.value, exc)
            else:
                previous_uuid = previous_marker.generation_uuid
                previous_full_backup = previous_marker.full_backup

        # An adopted legacy generation with unknown full/incremental lineage
        # is not a safe incremental base; force a full replacement.
        full = plan.full or previous_uuid is None or previous_full_backup is None
        estimate = self._storage_report("preflight", slot=plan.slot, full=full)
        if estimate.get("fits") is not True:
            reason = (
                "estimated backup growth plus the configured reserve does not fit "
                f"(estimate={estimate.get('estimated_next_operation_bytes')} bytes, "
                f"free={estimate.get('free_bytes')} bytes, reserve={estimate.get('reserve_bytes')} bytes)"
            )
            self._record_failure_safely(plan.slot, reason)
            return "postponed-low-space"
        transaction_id = str(uuid4())
        candidate_uuid = str(uuid4())
        candidate_parent = active_path.parent
        candidate_path = active_path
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
        ctx.transaction_started = True
        # The other slot must be a fully accepted backup before this target
        # slot is modified. Bootstrap's first Full A is the sole empty-root
        # exception; the immediately following Full B must see accepted A.
        self.transaction_manager.bootstrap_in_progress = bootstrap and plan.slot is Slot.A
        self.transaction_manager.verify_other_slot_fallback_before_write(tx)

        if full and self._path_exists(active_path):
            # Bootstrap Full A may run without an accepted peer. Preserve every
            # existing target containing data; an empty real directory is safe
            # to reuse as the initial writer destination.
            if bootstrap and not (ctx.accepted_slots or set()):
                try:
                    empty_target = self._is_empty_real_directory(active_path)
                except NeedsOperatorError:
                    self.transaction_manager.abort_preparing(writer_stopped=True)
                    ctx.transaction_started = False
                    raise
                if not empty_target:
                    self.transaction_manager.abort_preparing(writer_stopped=True)
                    ctx.transaction_started = False
                    raise NeedsOperatorError(
                        "refusing to replace an existing bootstrap target without a verified peer; "
                        "preserve or manually reconcile the existing data before retrying"
                    )
            else:
                safe_remove_tree(self.config.backup_root, active_path)
        ensure_directory(self.config.backup_root, active_path)

        if candidate_path.is_symlink():
            raise BackupToolError("target backup path is a symlink")
        if candidate_path.exists() and not candidate_path.is_dir():
            raise BackupToolError("target backup path is not a real directory")

        # Remove acceptance metadata before the writer touches this slot.
        # The target is WIP until the new receipt and PAYLOAD_AUDIT marker pass.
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
                for metadata_name in (".backup-complete.json", ".iphone-backup-generation.json"):
                    try:
                        inherited_info = os.stat(metadata_name, dir_fd=dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(inherited_info.st_mode):
                        raise BackupToolError(f"inherited acceptance metadata is not a regular file: {metadata_name}")
                    if inherited_info.st_nlink != 1:
                        raise BackupToolError(f"inherited acceptance metadata must be a single-link file: {metadata_name}")
                    os.unlink(metadata_name, dir_fd=dir_fd)
                os.fsync(dir_fd)
            except BackupToolError:
                raise
            except OSError as exc:
                raise BackupToolError(f"could not remove inherited completion receipt: {exc}") from exc
            finally:
                if dir_fd >= 0:
                    os.close(dir_fd)

        return _PreparedInPlaceTransaction(
            plan=plan,
            device=device,
            device_udid=device_udid,
            active_path=active_path,
            device_directory_name=device_directory_name,
            previous_uuid=previous_uuid,
            full=full,
            transaction_id=transaction_id,
            candidate_uuid=candidate_uuid,
            candidate_parent=candidate_parent,
            candidate_path=candidate_path,
            tx=tx,
        )

    def _attach_slot_file_handler(self, slot: Slot) -> None:
        logs_directory = (
            self.config.slot_a_logs_directory
            if slot is Slot.A
            else self.config.slot_b_logs_directory
        )
        ensure_directory(self.config.backup_root, logs_directory)
        parent_fd = -1
        fd = -1
        try:
            parent_fd = os.open(
                logs_directory,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
            flags = (
                os.O_WRONLY | os.O_APPEND | os.O_CREAT
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open("runner.log", flags, 0o600, dir_fd=parent_fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                os.close(fd)
                fd = -1
                raise NeedsOperatorError(
                    "slot runner.log must be a single-link regular file"
                )
            stream = os.fdopen(fd, "a", encoding="utf-8", closefd=True)
            fd = -1
            handler = logging.StreamHandler(stream)
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s"
            ))
            self.logger.addHandler(handler)
            self._slot_file_handler = handler
            self._slot_file_handler_stream = stream
        except OSError as exc:
            raise NeedsOperatorError(
                f"cannot safely open slot runner.log: {exc}"
            ) from exc
        finally:
            if fd >= 0:
                os.close(fd)
            if parent_fd >= 0:
                os.close(parent_fd)

    def _run_writer(
        self, ctx: _RunContext, prepared: _PreparedInPlaceTransaction
    ) -> None:
        now = ctx.now

        ensure_directory(
            self.config.backup_root,
            self.config.slot_a_logs_directory if prepared.plan.slot is Slot.A else self.config.slot_b_logs_directory,
        )
        tool_config = BackupToolConfig(
            executable=self.config.pymobiledevice3,
            device_udid=prepared.device_directory_name,
            mobdev2_host=prepared.device.host,
            timeout_seconds=self.config.backup_timeout_seconds,
            space_check_interval_seconds=self.config.space_check_interval_seconds,
            graceful_stop_seconds=self.config.graceful_stop_seconds,
            terminate_seconds=self.config.terminate_seconds,
            kill_reap_seconds=self.config.kill_reap_seconds,
            min_free_bytes=self.config.min_free_bytes,
            battery_check_interval_seconds=float(self.config.battery_check_interval_seconds),
            laptop_battery_during_floor_percent=self.config.laptop_battery_floor_during_percent,
            phone_battery_during_floor_percent=self.config.phone_battery_floor_during_percent,
            log_file=(
                self.config.slot_a_logs_directory
                if prepared.plan.slot is Slot.A
                else self.config.slot_b_logs_directory
            ) / "pymobiledevice3.log"
        )
        backup_tool = PymobiledeviceBackupTool(
            tool_config,
            free_space_probe=lambda path: self._validated_free_space(path, now),
            device_battery_probe=lambda timeout_seconds: read_device_batteries(
                prepared.device.host,
                prepared.device.udid,
                timeout_seconds=timeout_seconds,
            ),
            on_started=lambda pgid: self.transaction_manager.mark_writer_running(
                prepared.transaction_id, pgid
            ),
            on_stopped=lambda: self.transaction_manager.mark_writer_stopped(prepared.transaction_id),
        )
        info_signature_before = self._info_plist_signature(prepared.candidate_path)
        self.transaction_manager.mark_writer_starting(prepared.transaction_id)
        ctx.writer_stopped = False
        try:
            try:
                self._writer_active = True
                backup_tool.run(prepared.candidate_parent, full=prepared.full, storage_mount=self.config.storage_mountpoint)
            finally:
                self._writer_active = False
                if self._pending_storage_alert:
                    self._pending_storage_alert = False
                    free_at_warning = self._pending_storage_free
                    self._pending_storage_free = None
                    try:
                        if free_at_warning is not None:
                            self.alerts.storage_alert(free_at_warning, now)
                    except Exception:
                        self.logger.exception("could not send deferred low-space warning")
            ctx.writer_stopped = True
            self.storage_guard.validate()
            if prepared.candidate_path.is_symlink():
                raise BackupToolError(
                    "pymobiledevice3 produced a symlink instead of a device backup directory"
                )
            info_signature_after = self._info_plist_signature(prepared.candidate_path)
            if info_signature_after is None or info_signature_after == info_signature_before:
                raise BackupToolError(
                    "pymobiledevice3 returned without updating Info.plist; no completed backup attempt was evidenced"
                )
        except ShutdownIncompleteError:
            ctx.writer_stopped = False
            raise
        except BackupToolError:
            # Assumption: BackupToolError is raised by PymobiledeviceBackupTool.run only
            # after the writer process has exited (see backup_tool.py).
            ctx.writer_stopped = True
            raise

        return None

    def _audit_and_publish_marker(
        self, ctx: _RunContext, prepared: _PreparedInPlaceTransaction
    ) -> None:
        now = ctx.now
        if prepared.candidate_path.is_symlink() or not prepared.candidate_path.is_dir():
            raise BackupToolError("pymobiledevice3 completed without producing the expected device backup directory")

        pre_receipt_evidence, payload_hashes = self.verifier.verify_candidate_with_hashes(prepared.candidate_path, prepared.device_udid)
        if (
            not isinstance(pre_receipt_evidence, VerificationEvidence)
            or not has_payload_audit_evidence(pre_receipt_evidence)
        ):
            raise VerificationError("candidate did not pass the required PAYLOAD_AUDIT before receipt publication")

        manifest_db = prepared.candidate_path / "Manifest.db"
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
            prepared.candidate_path, prepared.device_udid, datetime.now(timezone.utc), manifest_digest,
            payload_hashes,
        )

        # The strict verifier is authoritative after the receipt is published.
        evidence = self.verifier.verify(prepared.candidate_path, prepared.device_udid)
        if pre_receipt_evidence.file_count is None or evidence.file_count is None:
            raise BackupToolError("verification evidence is missing file_count")
        if (
            not isinstance(evidence, VerificationEvidence)
            or not has_payload_audit_evidence(evidence)
            or evidence.file_count != pre_receipt_evidence.file_count
        ):
            raise VerificationError("candidate did not retain PAYLOAD_AUDIT evidence after receipt publication")
        marker = GenerationMarker(
            generation_uuid=prepared.candidate_uuid,
            transaction_id=prepared.transaction_id,
            slot=prepared.plan.slot,
            device_udid=prepared.device_udid,
            backup_format="mobilebackup2",
            tool_version=self._tool_version(),
            created_at=now.astimezone(timezone.utc),
            full_backup=prepared.full,
            parent_uuid=prepared.previous_uuid if not prepared.full else None,
            verification=evidence,
        )
        write_marker(prepared.candidate_path, marker)
        return None

    def _execute_writer_and_audit(
        self, ctx: _RunContext, prepared: _PreparedInPlaceTransaction
    ) -> None:
        self._run_writer(ctx, prepared)
        self._audit_and_publish_marker(ctx, prepared)

    def _register_and_promote(
        self, ctx: _RunContext, prepared: _PreparedInPlaceTransaction
    ) -> str:
        full = prepared.full
        self.transaction_manager.register_candidate(prepared.tx)
        result = self.transaction_manager.promote()
        if result == "rolled_back":
            self.logger.error(
                "backup attempt failed; the previous generation was restored: slot=%s device=%s",
                prepared.plan.slot.value,
                prepared.device_udid,
            )
            return "backup-failed:rolled-back"
        self.logger.info(
            "backup committed: slot=%s mode=%s device=%s host=%s",
            prepared.plan.slot.value,
            "full" if full else "incremental",
            prepared.device_udid,
            prepared.device.host,
        )
        if not self._complete_pending_settings_audit():
            return "backup-complete:settings-audit-pending"
        return f"backup-complete:{prepared.plan.slot.value}:{'full' if full else 'incremental'}:{result}"


    def _run_writer_and_verify(self, ctx: _RunContext) -> str:
        prepared = self._prepare_in_place_transaction(ctx)
        if isinstance(prepared, str):
            return prepared
        self._execute_writer_and_audit(ctx, prepared)
        return self._register_and_promote(ctx, prepared)

    def run_once(self, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("run time must be timezone-aware")
        try:
            try:
                self.storage_guard.validate()
            except (StorageIdentityError, StorageOperationError) as exc:
                self.logger.warning("storage validation failed before run: %s", exc)
                return "postponed-storage"
            with self.state_store.exclusive():
                return self._run_once_locked(now)
        except StateStoreError as exc:
            cause = exc.__cause__
            if isinstance(cause, LockBusyError):
                return "busy"
            if isinstance(cause, LockError):
                self.logger.error("cannot acquire runner lock: %s", cause)
                return "error"
            raise

    def _run_once_locked(self, now: datetime) -> str:
        """Run body; caller holds the shared coordinator lock."""
        ctx = _RunContext(now)
        try:
            outcome = self._check_state_and_alerts(ctx)
            if outcome is not None:
                return outcome
            outcome = self._plan_due_and_gate(ctx)
            if outcome is not None:
                return outcome
            outcome = self._discover_and_battery_gate(ctx)
            if outcome is not None:
                return outcome
            if ctx.plan is not None:
                self._attach_slot_file_handler(ctx.plan.slot)
            return self._run_writer_and_verify(ctx)
        except ShutdownIncompleteError as exc:
            self.logger.critical("backup writer shutdown could not be proven; target WIP preserved: %s", exc)
            return "needs-operator:writer-shutdown"
        except NeedsOperatorError as exc:
            self.logger.critical("transaction requires operator resolution: %s", exc)
            return "needs-operator"
        except DeviceDiscoveryError as exc:
            self.logger.warning("paired iPhone discovery failed: %s", exc)
            slot = self.state_store.load().scheduler.pending_slot or Slot.A
            self._record_failure_safely(Slot(slot), str(exc))
            return "device-unavailable"
        except LowBatteryError as exc:
            self.logger.warning("backup postponed by battery monitor: %s", exc)
            slot = self.state_store.load().scheduler.pending_slot or Slot.A
            if ctx.transaction_started and ctx.writer_stopped:
                try:
                    self._abort_preparing_if_safe(ctx.writer_stopped)
                except Exception:
                    self.logger.exception("could not clean up battery-postponed work-in-progress")
            try:
                self._record_attempt_failure(Slot(slot), str(exc))
            except Exception:
                self.logger.exception("could not record battery-postponed attempt")
            return "postponed-battery-low"
        except AdoptionError as exc:
            self.logger.error("existing generation could not be adopted: %s", exc)
            return "legacy-adoption-failed"
        except (BackupToolError, VerificationError, TransactionError, StorageIdentityError, StorageOperationError) as exc:
            if self._committed_transaction_needs_recovery():
                self.logger.exception("backup committed; transaction retirement/recovery remains pending")
                return "backup-committed-retirement-pending"
            if ctx.transaction_started and ctx.writer_stopped:
                try:
                    self._abort_preparing_if_safe(ctx.writer_stopped)
                except Exception as cleanup_error:
                    self.logger.critical("WIP cleanup failed; transaction preserved: %s", cleanup_error)
            classification = classify_error(exc)
            self.logger.error("backup attempt classification=%s: %s", classification, exc)
            slot = self.state_store.load().scheduler.pending_slot or Slot.A
            try:
                self._record_attempt_failure(Slot(slot), str(exc))
                self._notify_attempt_failed(Slot(slot), str(exc))
            except Exception:
                self.logger.exception("could not persist or deliver failure bookkeeping")
            if classification == "needs_operator":
                return "needs-operator"
            if classification == "retryable":
                return "postponed-storage"
            return "failed"
        except Exception as exc:
            if self._committed_transaction_needs_recovery():
                self.logger.exception("backup committed; transaction retirement/recovery remains pending")
                return "backup-committed-retirement-pending"
            if ctx.transaction_started and ctx.writer_stopped:
                try:
                    self._abort_preparing_if_safe(ctx.writer_stopped)
                except Exception as cleanup_error:
                    self.logger.critical("WIP cleanup failed; transaction preserved: %s", cleanup_error)
            classification = classify_error(exc)
            self.logger.exception("unexpected backup runner failure (classification=%s)", classification)
            slot = self.state_store.load().scheduler.pending_slot or Slot.A
            try:
                self._record_attempt_failure(Slot(slot), "unexpected runner failure")
                self._notify_attempt_failed(Slot(slot), "unexpected runner failure")
            except Exception:
                self.logger.exception("could not persist or deliver unexpected-failure bookkeeping")
            if classification == "needs_operator":
                return "needs-operator"
            if classification == "retryable":
                return "postponed-storage"
            return "error"
        finally:
            try:
                self._storage_report("after")
            except Exception:
                self.logger.exception("could not write final storage accounting report")
            if self._slot_file_handler is not None:
                self.logger.removeHandler(self._slot_file_handler)
                self._slot_file_handler.close()
                self._slot_file_handler = None
            if self._slot_file_handler_stream is not None:
                try:
                    self._slot_file_handler_stream.close()
                except OSError:
                    pass
                self._slot_file_handler_stream = None

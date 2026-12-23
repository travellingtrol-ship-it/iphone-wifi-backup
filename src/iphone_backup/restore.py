"""Explicit, keyring-backed encrypted backup restore over paired Wi-Fi."""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Callable

from .config import BackupConfig
from .durability import ensure_directory_path_nofollow
from .device_discovery import BonjourDeviceDiscovery, DeviceDiscoveryError
from .generation import GenerationError, read_marker
from .locking import ExclusiveRunLock, LockBusyError, LockError
from .models import Slot, VerificationLevel
from .state_store import StateStore
from .storage import StorageGuard, StorageOperationError, path_under_root, resolve_device_backup_path
from .verification import EncryptedBackupVerifier, VerificationError


class RestoreError(RuntimeError):
    """A restore could not be safely started or completed."""


def _tree_inventory(root: Path) -> tuple[tuple[object, ...], ...]:
    """Inventory a tree without following links; detect source mutation during copying."""
    records: list[tuple[object, ...]] = []
    root = Path(root)
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
        raise RestoreError("restore snapshot source is not a real directory")
    root_device = root_info.st_dev
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        directory = Path(current)
        for name in sorted(dirs + files):
            item = directory / name
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_dev != root_device:
                raise RestoreError("restore source contains a symlink or crosses a filesystem boundary")
            if stat.S_ISDIR(info.st_mode):
                kind = "directory"
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind = "file"
            else:
                raise RestoreError("restore source contains a special file or hard link")
            records.append((
                item.relative_to(root).as_posix(), kind, info.st_dev, info.st_ino,
                info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            ))
    return tuple(records)


def _make_readonly_snapshot(source: Path, destination: Path) -> None:
    """Copy a verified restore source into a private tree and make it read-only."""
    before = _tree_inventory(source)
    shutil.copytree(source, destination, symlinks=True, copy_function=shutil.copy2)
    after = _tree_inventory(source)
    if before != after:
        raise RestoreError("restore source changed while its private snapshot was being created")
    _tree_inventory(destination)
    for current, dirs, files in os.walk(destination, topdown=False, followlinks=False):
        directory = Path(current)
        for name in files:
            (directory / name).chmod(0o400)
        for name in dirs:
            (directory / name).chmod(0o500)
        directory.chmod(0o500)


def _make_tree_removable(root: Path) -> None:
    """Restore owner write permissions so TemporaryDirectory can clean the snapshot."""
    if not root.exists() or root.is_symlink():
        return
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        directory = Path(current)
        for name in files:
            item = directory / name
            if not item.is_symlink():
                item.chmod(0o600)
        for name in dirs:
            item = directory / name
            if not item.is_symlink():
                item.chmod(0o700)
        directory.chmod(0o700)


class BackupRestorer:
    def __init__(
        self,
        config: BackupConfig,
        verifier: EncryptedBackupVerifier,
        *,
        storage_guard=None,
        discovery_factory=None,
    ):
        self.config = config
        self.verifier = verifier
        self.storage_guard = storage_guard or StorageGuard(
            config.storage_mountpoint,
            config.filesystem_uuid,
        )
        self.discovery_factory = discovery_factory or (
            lambda udid: BonjourDeviceDiscovery(
                udid, timeout_seconds=config.discovery_timeout_seconds
            )
        )
        self.lock = ExclusiveRunLock(config.lock_path)

    def _inspect_restore_slots(self, filesystem_type: str) -> list[dict[str, object]]:
        """Return only accepted, freshly PAYLOAD_AUDIT-verified generations."""
        try:
            state = StateStore(self.config.state_directory / "state.json").load()
        except Exception as exc:
            raise RestoreError("cannot safely determine whether a slot has an incomplete backup attempt") from exc
        pending_slot = None
        if state.transaction is not None:
            transaction = state.transaction
            resume_phase = (
                transaction.operator_resume_phase
                if transaction.phase.value == "NEEDS_OPERATOR"
                else transaction.phase
            )
            post_commit_phases = {"COMMITTED", "RETIRE_INTENT", "RETIRING", "DONE"}
            if resume_phase is None or resume_phase.value not in post_commit_phases:
                pending_slot = transaction.slot
        elif state.scheduler.pending_slot is not None:
            pending_slot = state.scheduler.pending_slot

        records: list[dict[str, object]] = []
        accepted: list[tuple[object, dict[str, object]]] = []
        for slot in (Slot.A, Slot.B):
            if pending_slot is slot:
                records.append({
                    "slot": slot.value,
                    "accepted": False,
                    "reason": "latest attempt for this slot is failed or incomplete; it is not offered for restore",
                })
                continue
            try:
                slot_root = self.config.backup_root / f"Backup-{slot.value}"
                backup_path = resolve_device_backup_path(
                    self.config.backup_root, slot_root, self.config.device_udid
                )
                backup_root_info = self.config.backup_root.lstat()
                if stat.S_ISLNK(backup_root_info.st_mode) or not stat.S_ISDIR(backup_root_info.st_mode):
                    raise RestoreError("backup root is not a real directory")
                slot_root = path_under_root(self.config.backup_root, slot_root, allow_missing=False)
                backup_path = path_under_root(self.config.backup_root, backup_path, allow_missing=False)
                slot_info = slot_root.lstat()
                backup_info = backup_path.lstat()
                if (
                    not stat.S_ISDIR(slot_info.st_mode)
                    or not stat.S_ISDIR(backup_info.st_mode)
                    or slot_info.st_dev != backup_root_info.st_dev
                    or backup_info.st_dev != backup_root_info.st_dev
                    or os.path.ismount(slot_root)
                    or os.path.ismount(backup_path)
                ):
                    raise RestoreError("slot path is unsafe or crosses a filesystem boundary")
                marker = read_marker(backup_path)
                if marker.slot is not slot or marker.device_udid.casefold() != self.config.device_udid.casefold():
                    raise RestoreError("generation marker does not match the slot/device")
                if not (
                    marker.verification.level is VerificationLevel.PAYLOAD_AUDIT
                    or (marker.verification.level is VerificationLevel.PHYSICAL_RESTORE and marker.verification.payload_audit_ok)
                ) or not marker.verification.manifest_ok:
                    raise RestoreError("generation is not accepted at PAYLOAD_AUDIT level")
                if marker.durability is None or marker.durability.filesystem_type != filesystem_type:
                    raise RestoreError("generation has no matching filesystem durability evidence")
                evidence = self.verifier.verify(backup_path, self.config.device_udid)
                if (
                    not (
                        evidence.level is VerificationLevel.PAYLOAD_AUDIT
                        or (evidence.level is VerificationLevel.PHYSICAL_RESTORE and evidence.payload_audit_ok)
                    )
                    or not evidence.manifest_ok
                    or evidence.file_count != marker.verification.file_count
                ):
                    raise RestoreError("fresh full payload audit did not match the generation marker")
                record: dict[str, object] = {
                    "slot": slot.value,
                    "accepted": True,
                    "created_at": marker.created_at.isoformat(),
                    "verification_level": marker.verification.level.value,
                    "generation_uuid": marker.generation_uuid,
                }
                accepted.append((marker.created_at, record))
            except Exception as exc:
                records.append({
                    "slot": slot.value,
                    "accepted": False,
                    "reason": str(exc) or type(exc).__name__,
                })
        accepted.sort(key=lambda item: item[0], reverse=True)
        for index, (_created, record) in enumerate(accepted):
            if pending_slot is not None:
                record["position"] = "previous accepted (latest attempt failed or is incomplete)"
            else:
                record["position"] = "latest accepted" if index == 0 else "previous accepted"
            records.append(record)
        return records

    def list_accepted_backups(self) -> list[dict[str, object]]:
        """Show available accepted slots with dates and verification levels."""
        try:
            filesystem_type = self.storage_guard.validate()
            validate_backup_path = getattr(self.storage_guard, "validate_path_on_mount", None)
            if callable(validate_backup_path):
                validate_backup_path(self.config.backup_root)
        except Exception as exc:
            raise RestoreError("external backup SSD identity check failed") from exc
        return self._inspect_restore_slots(filesystem_type)

    def restore(
        self,
        slot: Slot,
        *,
        target_udid: str,
        confirmed_target_udid: str,
        confirm_only_backup: bool = False,
    ) -> None:
        if not target_udid or confirmed_target_udid != target_udid:
            raise RestoreError("restore confirmation must exactly match the target device UDID")
        try:
            self.lock.acquire()
        except LockBusyError as exc:
            raise RestoreError("another backup or restore operation currently holds the lock") from exc
        except LockError as exc:
            raise RestoreError(f"restore lock could not be acquired safely: {exc}") from exc
        try:
            self._restore_locked(slot, target_udid, confirm_only_backup=confirm_only_backup)
        finally:
            self.lock.release()

    def _restore_locked(
        self, slot: Slot, target_udid: str, *, confirm_only_backup: bool = False
    ) -> None:
        try:
            filesystem_type = self.storage_guard.validate()
            validate_backup_path = getattr(self.storage_guard, "validate_path_on_mount", None)
            if callable(validate_backup_path):
                validate_backup_path(self.config.backup_root)
        except Exception as exc:
            raise RestoreError("external backup SSD identity check failed") from exc

        source_udid = self.config.device_udid
        available = self._inspect_restore_slots(filesystem_type)
        accepted_backups = [item for item in available if item.get("accepted") is True]
        if len(accepted_backups) == 1 and not confirm_only_backup:
            raise RestoreError("only one accepted backup is available; repeat restore with explicit single-backup confirmation")
        selected = next((item for item in available if item.get("slot") == slot.value), None)
        if selected is None or selected.get("accepted") is not True:
            reason = selected.get("reason", "selected slot is not an accepted backup") if selected else "selected slot is not available"
            raise RestoreError(f"selected backup is not offered for restore: {reason}")
        slot_root = self.config.backup_root / f"Backup-{slot.value}"
        try:
            backup_path = resolve_device_backup_path(
                self.config.backup_root, slot_root, source_udid
            )
            backup_root_info = self.config.backup_root.lstat()
            if stat.S_ISLNK(backup_root_info.st_mode) or not stat.S_ISDIR(backup_root_info.st_mode):
                raise RestoreError("backup root is not a real directory")
            slot_root = path_under_root(self.config.backup_root, slot_root, allow_missing=False)
            backup_path = path_under_root(self.config.backup_root, backup_path, allow_missing=False)
            slot_info = slot_root.lstat()
            backup_info = backup_path.lstat()
            if (
                not stat.S_ISDIR(slot_info.st_mode)
                or not stat.S_ISDIR(backup_info.st_mode)
                or slot_info.st_dev != backup_root_info.st_dev
                or backup_info.st_dev != backup_root_info.st_dev
                or os.path.ismount(slot_root)
                or os.path.ismount(backup_path)
            ):
                raise RestoreError("selected backup path crosses a filesystem boundary or is not a directory")
            slot_identity = (slot_info.st_dev, slot_info.st_ino)
            backup_identity = (backup_info.st_dev, backup_info.st_ino)
        except RestoreError:
            raise
        except (StorageOperationError, OSError) as exc:
            raise RestoreError("selected backup path is missing or unsafe") from exc
        try:
            marker = read_marker(backup_path)
        except GenerationError as exc:
            raise RestoreError("selected backup has no valid generation marker") from exc
        if marker.slot is not slot or marker.device_udid.casefold() != source_udid.casefold():
            raise RestoreError("selected generation marker does not match the requested backup")
        if not (
            marker.verification.level is VerificationLevel.PAYLOAD_AUDIT
            or (marker.verification.level is VerificationLevel.PHYSICAL_RESTORE and marker.verification.payload_audit_ok)
        ) or not marker.verification.manifest_ok:
            raise RestoreError("selected backup is not accepted at PAYLOAD_AUDIT level")
        if marker.durability is None:
            raise RestoreError("selected backup has no recorded filesystem durability evidence")
        if marker.durability.filesystem_type != filesystem_type:
            raise RestoreError("selected backup durability evidence is for a different filesystem type")
        state_directory_fd = -1
        try:
            state_directory_fd = ensure_directory_path_nofollow(self.config.state_directory)
            with tempfile.TemporaryDirectory(
                prefix="iphone-restore-", dir=f"/proc/self/fd/{state_directory_fd}"
            ) as private_directory:
                snapshot_parent = Path(private_directory)
                snapshot_backup = snapshot_parent / source_udid
                try:
                    try:
                        current_slot = path_under_root(self.config.backup_root, slot_root, allow_missing=False)
                        current_backup = path_under_root(self.config.backup_root, backup_path, allow_missing=False)
                        slot_before = current_slot.lstat()
                        backup_before = current_backup.lstat()
                        if (slot_before.st_dev, slot_before.st_ino) != slot_identity:
                            raise RestoreError("selected backup slot identity changed before snapshot creation")
                        if (backup_before.st_dev, backup_before.st_ino) != backup_identity:
                            raise RestoreError("selected backup identity changed before snapshot creation")
                        _make_readonly_snapshot(current_backup, snapshot_backup)
                        slot_after = current_slot.lstat()
                        backup_after = current_backup.lstat()
                        if (slot_after.st_dev, slot_after.st_ino) != slot_identity:
                            raise RestoreError("selected backup slot identity changed during snapshot creation")
                        if (backup_after.st_dev, backup_after.st_ino) != backup_identity:
                            raise RestoreError("selected backup identity changed during snapshot creation")
                        snapshot_marker = read_marker(snapshot_backup)
                        if snapshot_marker.generation_uuid != marker.generation_uuid or snapshot_marker.device_udid.casefold() != source_udid.casefold():
                            raise RestoreError("private restore snapshot has a different generation identity")
                        evidence = self.verifier.verify(snapshot_backup, source_udid)
                        if (
                            not (
                                evidence.level is VerificationLevel.PAYLOAD_AUDIT
                                or (evidence.level is VerificationLevel.PHYSICAL_RESTORE and evidence.payload_audit_ok)
                            )
                            or evidence.file_count != marker.verification.file_count
                        ):
                            raise RestoreError("private restore snapshot failed PAYLOAD_AUDIT or differs from its generation marker")
                    except RestoreError:
                        raise
                    except (OSError, GenerationError, VerificationError, shutil.Error) as exc:
                        raise RestoreError("could not create and verify a private restore snapshot") from exc
    
                    discovery = self.discovery_factory(target_udid)
                    try:
                        device = discovery.discover()
                    except DeviceDiscoveryError as exc:
                        raise RestoreError("target iPhone could not be discovered over paired Wi-Fi") from exc
                    if device is None or device.udid.casefold() != target_udid.casefold():
                        raise RestoreError("target iPhone is not currently discoverable over paired Wi-Fi")
    
                    try:
                        password = self.verifier.backup_password()
                    except VerificationError as exc:
                        raise RestoreError("backup encryption password is unavailable from Secret Service") from exc
    
                    try:
                        asyncio.run(self._restore_async(
                            host=device.host,
                            target_udid=target_udid,
                            source_udid=source_udid,
                            slot_root=snapshot_parent,
                            password=password,
                        ))
                    except Exception as exc:
                        raise RestoreError(f"encrypted restore failed ({type(exc).__name__})") from exc
    
                finally:
                    _make_tree_removable(snapshot_backup)
        except RestoreError:
            raise
        except OSError as exc:
            raise RestoreError("private restore snapshot could not be created on the internal disk") from exc
        finally:
            if state_directory_fd >= 0:
                os.close(state_directory_fd)

    async def _restore_async(
        self,
        *,
        host: str,
        target_udid: str,
        source_udid: str,
        slot_root: Path,
        password: str,
    ) -> None:
        try:
            from pymobiledevice3.lockdown import create_using_mobdev2
            from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
        except ImportError as exc:
            raise RestoreError("pymobiledevice3 restore API is unavailable") from exc

        async with await create_using_mobdev2(host) as lockdown:
            if lockdown.udid.casefold() != target_udid.casefold():
                raise RestoreError("Wi-Fi lockdown connection reached an unexpected target device")
            async with Mobilebackup2Service(lockdown) as service:
                await service.restore(
                    backup_directory=slot_root,
                    source=source_udid,
                    password=password,
                    copy=True,
                    settings=True,
                    reboot=True,
                    remove=False,
                    skip_apps=False,
                )

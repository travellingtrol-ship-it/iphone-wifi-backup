"""Explicit, keyring-backed encrypted backup restore over paired Wi-Fi."""
from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Callable

from .config import BackupConfig
from .device_discovery import BonjourDeviceDiscovery, DeviceDiscoveryError
from .generation import GenerationError, read_marker
from .locking import ExclusiveRunLock, LockBusyError
from .models import Slot
from .storage import StorageGuard, StorageOperationError, path_under_root
from .verification import EncryptedBackupVerifier, VerificationError


class RestoreError(RuntimeError):
    """A restore could not be safely started or completed."""


class BackupRestorer:
    def __init__(
        self,
        config: BackupConfig,
        verifier: EncryptedBackupVerifier,
        *,
        storage_guard=None,
        discovery_factory=BonjourDeviceDiscovery,
    ):
        self.config = config
        self.verifier = verifier
        self.storage_guard = storage_guard or StorageGuard(
            config.storage_mountpoint,
            config.filesystem_uuid,
        )
        self.discovery_factory = discovery_factory
        self.lock = ExclusiveRunLock(config.lock_path)

    def restore(
        self,
        slot: Slot,
        *,
        target_udid: str,
        confirmed_target_udid: str,
    ) -> None:
        if not target_udid or confirmed_target_udid != target_udid:
            raise RestoreError("restore confirmation must exactly match the target device UDID")
        try:
            self.lock.acquire()
        except LockBusyError as exc:
            raise RestoreError("another backup or restore operation currently holds the lock") from exc
        try:
            self._restore_locked(slot, target_udid)
        finally:
            self.lock.release()

    def _restore_locked(self, slot: Slot, target_udid: str) -> None:
        try:
            filesystem_type = self.storage_guard.validate()
        except Exception as exc:
            raise RestoreError("external backup SSD identity check failed") from exc

        source_udid = self.config.device_udid
        slot_root = self.config.backup_root / f"Backup-{slot.value}"
        backup_path = slot_root / source_udid
        try:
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
        if marker.slot is not slot or marker.device_udid != source_udid:
            raise RestoreError("selected generation marker does not match the requested backup")
        if marker.durability is None:
            raise RestoreError("selected backup has no recorded filesystem durability evidence")
        if marker.durability.filesystem_type != filesystem_type:
            raise RestoreError("selected backup durability evidence is for a different filesystem type")
        try:
            self.verifier.verify(backup_path, source_udid)
        except VerificationError as exc:
            raise RestoreError("selected encrypted backup did not pass manifest verification") from exc

        discovery = self.discovery_factory(target_udid)
        try:
            device = discovery.discover()
        except DeviceDiscoveryError as exc:
            raise RestoreError("target iPhone could not be discovered over paired Wi-Fi") from exc
        if device is None or device.udid != target_udid:
            raise RestoreError("target iPhone is not currently discoverable over paired Wi-Fi")

        try:
            password = self.verifier.backup_password()
        except VerificationError as exc:
            raise RestoreError("backup encryption password is unavailable from Secret Service") from exc

        try:
            slot_root = path_under_root(self.config.backup_root, slot_root, allow_missing=False)
            backup_path = path_under_root(self.config.backup_root, backup_path, allow_missing=False)
            slot_now = slot_root.lstat()
            backup_now = backup_path.lstat()
            if (
                (slot_now.st_dev, slot_now.st_ino) != slot_identity
                or (backup_now.st_dev, backup_now.st_ino) != backup_identity
            ):
                raise RestoreError("selected backup path identity changed before restore")
        except RestoreError:
            raise
        except (StorageOperationError, OSError) as exc:
            raise RestoreError("selected backup path became unsafe before restore") from exc

        try:
            asyncio.run(self._restore_async(
                host=device.host,
                target_udid=target_udid,
                source_udid=source_udid,
                slot_root=slot_root,
                password=password,
            ))
        except Exception as exc:
            raise RestoreError(f"encrypted restore failed ({type(exc).__name__})") from exc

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
            if lockdown.udid != target_udid:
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

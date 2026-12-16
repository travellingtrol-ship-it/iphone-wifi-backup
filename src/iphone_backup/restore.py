"""Explicit, keyring-backed encrypted backup restore over paired Wi-Fi."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable

from .config import BackupConfig
from .device_discovery import BonjourDeviceDiscovery, DeviceDiscoveryError
from .generation import GenerationError, read_marker
from .locking import ExclusiveRunLock, LockBusyError
from .models import Slot
from .storage import StorageGuard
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

        password = self.verifier.backup_password()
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

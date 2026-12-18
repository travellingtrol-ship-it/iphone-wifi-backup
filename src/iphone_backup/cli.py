"""Command-line entry point for the clean iPhone backup runner."""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

from .config import BackupConfig, ConfigurationError
from .durability import ensure_directory_path_nofollow
from .generation import GenerationError, read_marker
from .models import Slot
from .runner import BackupRunner
from .transaction import NeedsOperatorError, TransactionError
from .restore import BackupRestorer, RestoreError
from .retry import RetryStateStore, RetryStateError
from .inplace import InPlaceJournalStore, InPlaceError
from .state_store import StateStore
from .storage import (
    StorageIdentityError, StorageGuard, StorageOperationError, available_bytes,
    resolve_device_backup_path,
)
from .verification import EncryptedBackupVerifier, VerificationConfig, VerificationError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="iphone-backup")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("~/.config/iphone-backup/config.toml").expanduser(),
        help="TOML configuration file",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run", help="run one scheduled backup/recovery cycle")
    subparsers.add_parser("status", help="show scheduler and storage status")
    verify = subparsers.add_parser("verify", help="verify the active encrypted backup")
    verify.add_argument("--slot", choices=("A", "B"), required=True)
    restore = subparsers.add_parser("restore", help="restore a verified backup to a paired iPhone")
    restore.add_argument("--slot", choices=("A", "B"), required=True)
    restore.add_argument("--target-udid", required=True, help="UDID of the destination iPhone")
    restore.add_argument(
        "--confirm-target-udid",
        required=True,
        help="repeat the exact destination UDID to authorize the destructive restore",
    )
    resolve = subparsers.add_parser(
        "resolve", help="explicitly resolve a transaction requiring operator intervention"
    )
    resolve.add_argument("--transaction-id", required=True)
    resolve.add_argument("--confirm-transaction-id", required=True)
    resolve.add_argument("--action", choices=("resume", "rollback", "confirm-writer-stopped"), required=True)
    initialize = subparsers.add_parser(
        "initialize", help="verify existing A/B generations and create the first state journal"
    )
    initialize.add_argument("--confirm-device-udid", required=True)
    initialize.add_argument("--confirm-backup-root", required=True)
    initialize.add_argument(
        "--confirm-writer-stopped",
        action="store_true",
        help="confirm that all legacy backup writers have stopped before cutover",
    )
    initialize.add_argument(
        "--archive-legacy-state",
        action="store_true",
        help="archive and import the stopped legacy schema-1 scheduler journal",
    )
    return parser



class PinnedRotatingFileHandler(logging.Handler):
    """Size-rotating log using a pinned directory fd and dir_fd-relative renames."""

    def __init__(self, state_directory: Path, *, maxBytes: int = 5 * 1024 * 1024,
                 backupCount: int = 5, encoding: str = "utf-8"):
        super().__init__()
        if maxBytes <= 0 or backupCount < 1:
            raise ValueError("log size and backup count must be positive")
        self.max_bytes = maxBytes
        self.backup_count = backupCount
        self.encoding = encoding
        self._directory_fd = ensure_directory_path_nofollow(state_directory)
        self._file_fd = -1
        try:
            self._file_fd = self._open_active()
        except BaseException:
            os.close(self._directory_fd)
            self._directory_fd = -1
            raise

    def _checked_regular(self, name: str) -> bool:
        import stat
        try:
            info = os.stat(name, dir_fd=self._directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"log rotation entry is not a single-link regular file: {name}")
        return True

    def _open_active(self) -> int:
        import stat
        fd = os.open(
            "runner.log",
            os.O_WRONLY | os.O_APPEND | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600, dir_fd=self._directory_fd,
        )
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise OSError("runner.log is not a single-link regular file")
        return fd

    def _rotate(self) -> None:
        if self._file_fd >= 0:
            os.fsync(self._file_fd)
            os.close(self._file_fd)
            self._file_fd = -1
        oldest = f"runner.log.{self.backup_count}"
        if self._checked_regular(oldest):
            os.unlink(oldest, dir_fd=self._directory_fd)
        for index in range(self.backup_count - 1, 0, -1):
            source, destination = f"runner.log.{index}", f"runner.log.{index + 1}"
            if self._checked_regular(source):
                if self._checked_regular(destination):
                    os.unlink(destination, dir_fd=self._directory_fd)
                os.replace(source, destination,
                           src_dir_fd=self._directory_fd, dst_dir_fd=self._directory_fd)
        if self._checked_regular("runner.log"):
            if self._checked_regular("runner.log.1"):
                os.unlink("runner.log.1", dir_fd=self._directory_fd)
            os.replace("runner.log", "runner.log.1",
                       src_dir_fd=self._directory_fd, dst_dir_fd=self._directory_fd)
        self._file_fd = self._open_active()
        os.fsync(self._directory_fd)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            data = (self.format(record) + "\n").encode(self.encoding, errors="backslashreplace")
            info = os.fstat(self._file_fd)
            if info.st_size > 0 and info.st_size + len(data) > self.max_bytes:
                self._rotate()
            view = memoryview(data)
            while view:
                written = os.write(self._file_fd, view)
                if written <= 0:
                    raise OSError("short write to runner log")
                view = view[written:]
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        try:
            fd = getattr(self, "_file_fd", -1)
            if fd >= 0:
                self._file_fd = -1
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            directory_fd = getattr(self, "_directory_fd", -1)
            if directory_fd >= 0:
                self._directory_fd = -1
                os.close(directory_fd)
            super().close()


def _configure_logging(config: BackupConfig) -> logging.Logger:
    logger = logging.getLogger("iphone_backup")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = PinnedRotatingFileHandler(
        config.state_directory,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(console)
    return logger


def _status(config: BackupConfig) -> int:
    state = StateStore(config.state_directory / "state.json").load()
    result = {
        "revision": state.revision,
        "last_success_at": state.scheduler.last_success_at.isoformat() if state.scheduler.last_success_at else None,
        "last_full_a_at": state.scheduler.last_full_a_at.isoformat() if state.scheduler.last_full_a_at else None,
        "last_full_b_at": state.scheduler.last_full_b_at.isoformat() if state.scheduler.last_full_b_at else None,
        "last_slot": state.scheduler.last_slot.value,
        "pending_slot": state.scheduler.pending_slot.value if state.scheduler.pending_slot else None,
        "transaction_phase": state.transaction.phase.value if state.transaction else None,
        "recovery_note": state.transaction.recovery_note if state.transaction else None,
        "transaction_id": state.transaction.transaction_id if state.transaction else None,
        "operator_resume_phase": (
            state.transaction.operator_resume_phase.value
            if state.transaction and state.transaction.operator_resume_phase else None
        ),
        "storage_mounted": False,
        "free_bytes": None,
        "notifications": {
            "email_configured": bool(
                config.notifications.email_sender and config.notifications.email_recipient
            ),
            "iphone_configured": bool(
                config.notifications.ntfy_server and config.notifications.ntfy_topic
            ),
        },
    }
    result["notifications"]["all_required_channels_configured"] = (
        result["notifications"]["email_configured"]
        and result["notifications"]["iphone_configured"]
    )
    try:
        retry = RetryStateStore(config.state_directory / "retry-state.json").load()
        result["retry"] = {
            "attempts": retry.attempts,
            "next_retry_at": retry.next_retry_at.isoformat() if retry.next_retry_at else None,
            "last_failure_at": retry.last_failure_at.isoformat() if retry.last_failure_at else None,
            "last_error": retry.last_error,
            "failure_class": retry.failure_class,
        }
    except RetryStateError as exc:
        result["retry_state_error"] = str(exc)
    try:
        in_place = InPlaceJournalStore(config.state_directory / "in-place-transaction.json").load()
        result["in_place_transaction"] = (
            {
                "transaction_id": in_place.transaction_id,
                "target_slot": in_place.target_slot,
                "anchor_slot": in_place.anchor_slot,
                "phase": in_place.phase,
                "full_backup": in_place.full_backup,
                "started_at": in_place.started_at.isoformat(),
                "error": in_place.error,
            } if in_place else None
        )
    except InPlaceError as exc:
        result["in_place_journal_error"] = str(exc)
    try:
        StorageGuard(config.storage_mountpoint, config.filesystem_uuid).validate()
        free_bytes = available_bytes(config.storage_mountpoint)
    except (StorageIdentityError, StorageOperationError, OSError):
        result["storage_mounted"] = False
        result["free_bytes"] = None
    else:
        result["storage_mounted"] = True
        result["free_bytes"] = free_bytes
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _verify(config: BackupConfig, slot: Slot) -> int:
    guard = StorageGuard(config.storage_mountpoint, config.filesystem_uuid)
    guard.validate()
    guard.validate_path_on_mount(config.backup_root)
    backup_path = resolve_device_backup_path(
        config.backup_root,
        config.backup_root / f"Backup-{slot.value}",
        config.device_udid,
    )
    verifier = EncryptedBackupVerifier(VerificationConfig(
        device_udid=config.device_udid,
        keyring_service=config.keyring_service,
        secret_tool=config.secret_tool,
    ))
    evidence = verifier.verify(backup_path, config.device_udid)
    marker_data = None
    try:
        marker = read_marker(backup_path)
        if marker.slot is not slot or marker.device_udid.casefold() != config.device_udid.casefold():
            raise VerificationError("generation marker does not match the requested slot/device")
        marker_data = {
            "generation_uuid": marker.generation_uuid,
            "durability_recorded": marker.durability is not None,
            "full_backup": marker.full_backup,
            "parent_uuid": marker.parent_uuid,
        }
    except GenerationError:
        marker_data = {"legacy_marker": "missing_or_invalid"}
    print(json.dumps({
        "slot": slot.value,
        "device_udid": config.device_udid,
        "verification_level": evidence.level.value,
        "manifest_ok": evidence.manifest_ok,
        "file_count": evidence.file_count,
        "verified_at": evidence.verified_at.isoformat() if evidence.verified_at else None,
        "generation": marker_data,
    }, indent=2, sort_keys=True))
    return 0


def _run_exit_code(result: str) -> int:
    """Map every runner outcome explicitly; unresolved states must fail the service."""
    if result.startswith("needs-operator"):
        return 2
    if result in {
        "idle",
        "busy",
        "not-due",
        "device-unavailable",
        "postponed-low-space",
        "recovered:committed",
        "recovered:rolled_back",
        "recovered:in-place-commit",
        "retry-backoff",
        "postponed-low-space-preflight",
    }:
        return 0
    if result.startswith("backup-complete:") and "settings-audit-pending" not in result:
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = BackupConfig.load(args.config)
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}")
        return 2

    if args.command == "status":
        return _status(config)
    if args.command == "initialize":
        try:
            result = BackupRunner(config).initialize_state(
                confirm_device_udid=args.confirm_device_udid,
                confirm_backup_root=args.confirm_backup_root,
                confirm_writer_stopped=args.confirm_writer_stopped,
                archive_legacy_state=args.archive_legacy_state,
            )
        except (NeedsOperatorError, TransactionError, StorageIdentityError, StorageOperationError) as exc:
            print(f"Initialization failed: {exc}")
            return 2
        except Exception as exc:
            print(f"Initialization failed: {type(exc).__name__}")
            return 2
        print(f"Initialization result: {result}")
        return 0
    if args.command == "resolve":
        if args.transaction_id != args.confirm_transaction_id:
            print("Transaction resolution refused: the confirmation ID does not match.")
            return 2
        try:
            result = BackupRunner(config).resolve_transaction(
                args.transaction_id, args.action
            )
        except (NeedsOperatorError, TransactionError, StorageIdentityError, StorageOperationError) as exc:
            print(f"Transaction resolution failed: {exc}")
            return 2
        except Exception as exc:
            print(f"Transaction resolution failed: {type(exc).__name__}")
            return 2
        print(f"Transaction resolution result: {result}")
        return 0
    if args.command == "verify":
        try:
            return _verify(config, Slot(args.slot))
        except (StorageIdentityError, VerificationError) as exc:
            print(f"Verification failed: {exc}")
            return 1
    if args.command == "restore":
        verifier = EncryptedBackupVerifier(VerificationConfig(
            device_udid=config.device_udid,
            keyring_service=config.keyring_service,
            secret_tool=config.secret_tool,
        ))
        restorer = BackupRestorer(config, verifier)
        try:
            print(
                f"Restoring encrypted backup slot {args.slot} to {args.target_udid}. "
                "The target iPhone's data will be replaced."
            )
            restorer.restore(
                Slot(args.slot),
                target_udid=args.target_udid,
                confirmed_target_udid=args.confirm_target_udid,
            )
        except RestoreError as exc:
            print(f"Restore failed: {exc}")
            return 1
        print("Restore command completed. Physical restore and post-restore validation remain untested.")
        return 0

    logger = _configure_logging(config)
    result = BackupRunner(config, logger=logger).run_once()
    logger.info("run result: %s", result)
    return _run_exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())

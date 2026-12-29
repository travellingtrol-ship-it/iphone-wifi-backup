"""Command-line entry point for the clean iPhone backup runner."""
from __future__ import annotations

import argparse
import json
import logging
import uuid
from pathlib import Path

from .config import BackupConfig, ConfigurationError
from .generation import GenerationError, read_marker
from .models import Slot
from .restore import BackupRestorer, RestoreError
from .runner import BackupRunner
from .state_store import StateStore
from .storage import (
    StorageIdentityError,
    StorageGuard,
    StorageOperationError,
    available_bytes,
    resolve_device_backup_path,
)
from .transaction import NeedsOperatorError, TransactionError
from .verification import (
    EncryptedBackupVerifier,
    VerificationConfig,
    VerificationError,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="iphone-backup")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("~/.config/iphone-backup/config.toml").expanduser(),
        help="TOML configuration file",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "run",
        help="run one scheduled backup/recovery cycle",
    )
    subparsers.add_parser(
        "status",
        help="show scheduler and storage status",
    )

    setup = subparsers.add_parser(
        "setup",
        help="interactive storage setup wizard (writes one config per phone)",
    )
    setup.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="directory to write per-phone config files into",
    )
    setup.add_argument(
        "--force",
        action="store_true",
        help="replace an existing per-phone config file",
    )

    verify = subparsers.add_parser(
        "verify",
        help="verify the active encrypted backup",
    )
    verify.add_argument("--slot", choices=("A", "B"), required=True)

    restore = subparsers.add_parser(
        "restore",
        help="restore a verified backup to a paired iPhone",
    )
    restore.add_argument(
        "--slot",
        choices=("A", "B"),
        help="explicitly choose the accepted backup slot",
    )
    restore.add_argument(
        "--target-udid",
        help="UDID of the destination iPhone",
    )
    restore.add_argument(
        "--expected-generation-uuid",
        help=(
            "generation UUID printed by the backup listing; "
            "required before an actual restore starts"
        ),
    )
    restore.add_argument(
        "--confirm-only-backup",
        action="store_true",
        help="confirm restoring when only one accepted backup is available",
    )
    restore.add_argument(
        "--confirm-target-udid",
        help="repeat the exact destination UDID to authorize the destructive restore",
    )

    resolve = subparsers.add_parser(
        "resolve",
        help="explicitly resolve a transaction requiring operator intervention",
    )
    resolve.add_argument("--transaction-id", required=True)
    resolve.add_argument("--confirm-transaction-id", required=True)
    resolve.add_argument(
        "--action",
        choices=(
            "resume",
            "rollback",
            "confirm-writer-stopped",
            "abandon-unapplied-swap",
            "abandon-in-place-wip",
        ),
        required=True,
    )

    initialize = subparsers.add_parser(
        "initialize",
        help="verify existing A/B generations and create the first state journal",
    )
    initialize.add_argument("--confirm-device-udid", required=True)
    initialize.add_argument("--confirm-backup-root", required=True)
    initialize.add_argument(
        "--confirm-writer-stopped",
        action="store_true",
        help="confirm that all legacy backup writers have stopped before cutover",
    )

    return parser


def _configure_logging() -> logging.Logger:
    """Configure console logging only.

    File logging is configured by the runner after it has selected the
    owning slot, so a log is never written to a shared state/log directory.
    """
    logger = logging.getLogger("iphone_backup")
    logger.setLevel(logging.INFO)

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    console = logging.StreamHandler()
    console.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    logger.addHandler(console)
    return logger


def _status(config: BackupConfig) -> int:
    storage_guard = StorageGuard(config.storage_mountpoint, config.filesystem_uuid)
    storage_guard.validate()
    state = StateStore(config).load()
    result = {
        "revision": state.revision,
        "last_success_at": (
            state.scheduler.last_success_at.isoformat()
            if state.scheduler.last_success_at
            else None
        ),
        "last_full_a_at": (
            state.scheduler.last_full_a_at.isoformat()
            if state.scheduler.last_full_a_at
            else None
        ),
        "full_a_anchor_at": (
            state.scheduler.full_a_anchor_at.isoformat()
            if state.scheduler.full_a_anchor_at
            else None
        ),
        "last_full_b_at": (
            state.scheduler.last_full_b_at.isoformat()
            if state.scheduler.last_full_b_at
            else None
        ),
        "last_slot": state.scheduler.last_slot.value,
        "pending_slot": (
            state.scheduler.pending_slot.value
            if state.scheduler.pending_slot
            else None
        ),
        "transaction_phase": (
            state.transaction.phase.value
            if state.transaction
            else None
        ),
        "recovery_note": (
            state.transaction.recovery_note
            if state.transaction
            else None
        ),
        "last_fallback_warning": state.last_fallback_warning,
        "transaction_id": (
            state.transaction.transaction_id
            if state.transaction
            else None
        ),
        "operator_resume_phase": (
            state.transaction.operator_resume_phase.value
            if state.transaction
            and state.transaction.operator_resume_phase
            else None
        ),
        "storage_mounted": False,
        "free_bytes": None,
    }

    try:
        StorageGuard(
            config.storage_mountpoint,
            config.filesystem_uuid,
        ).validate()
        free_bytes = available_bytes(config.storage_mountpoint)
    except (
        StorageIdentityError,
        StorageOperationError,
        OSError,
    ):
        result["storage_mounted"] = False
        result["free_bytes"] = None
    else:
        result["storage_mounted"] = True
        result["free_bytes"] = free_bytes

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _verify(config: BackupConfig, slot: Slot) -> int:
    guard = StorageGuard(
        config.storage_mountpoint,
        config.filesystem_uuid,
    )
    guard.validate()
    guard.validate_path_on_mount(config.backup_root)

    # Stage 2b-1 intentionally retains the current writer destination layout.
    backup_path = resolve_device_backup_path(
        config.backup_root,
        config.slot_a_backup_directory if slot is Slot.A else config.slot_b_backup_directory,
        config.device_udid,
    )

    verifier = EncryptedBackupVerifier(
        VerificationConfig(
            device_udid=config.device_udid,
            keyring_service=config.keyring_service,
            secret_tool=config.secret_tool,
        )
    )
    evidence = verifier.verify(backup_path, config.device_udid)

    marker_data = None
    try:
        marker = read_marker(backup_path)
        if (
            marker.slot is not slot
            or marker.device_udid.casefold()
            != config.device_udid.casefold()
        ):
            raise VerificationError(
                "generation marker does not match the requested slot/device"
            )
        marker_data = {
            "generation_uuid": marker.generation_uuid,
            "durability_recorded": marker.durability is not None,
            "full_backup": marker.full_backup,
            "parent_uuid": marker.parent_uuid,
        }
    except GenerationError:
        marker_data = {"legacy_marker": "missing_or_invalid"}

    print(
        json.dumps(
            {
                "slot": slot.value,
                "device_udid": config.device_udid,
                "verification_level": evidence.level.value,
                "manifest_ok": evidence.manifest_ok,
                "file_count": evidence.file_count,
                "verified_at": (
                    evidence.verified_at.isoformat()
                    if evidence.verified_at
                    else None
                ),
                "generation": marker_data,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _run_exit_code(result: str) -> int:
    """Map every runner outcome explicitly; unresolved states fail the service."""
    if result.startswith("needs-operator"):
        return 2

    if result in {
        "idle",
        "not-due",
        "device-unavailable",
        "postponed-low-space",
        "postponed-battery-low",
        "postponed-storage",
        "backoff",
        "recovered:committed",
        "recovered:rolled_back",
    }:
        return 0

    if (
        result.startswith("backup-complete:")
        and "settings-audit-pending" not in result
    ):
        return 0

    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    if args.command == "setup":
        from .setup_wizard import SetupWizardError, run_setup
        try:
            run_setup(config_dir=args.config_dir, force=args.force)
        except SetupWizardError as exc:
            print(f"Setup failed: {exc}")
            return 2
        return 0

    try:
        config = BackupConfig.load(args.config)
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}")
        return 2

    if args.command == "status":
        try:
            return _status(config)
        except Exception as exc:
            print(f"Status unavailable: {type(exc).__name__}: {exc}")
            return 2

    if args.command == "initialize":
        try:
            result = BackupRunner(config).initialize_state(
                confirm_device_udid=args.confirm_device_udid,
                confirm_backup_root=args.confirm_backup_root,
                confirm_writer_stopped=args.confirm_writer_stopped,
            )
        except (
            NeedsOperatorError,
            TransactionError,
            StorageIdentityError,
            StorageOperationError,
        ) as exc:
            print(f"Initialization failed: {exc}")
            return 2
        except Exception as exc:
            print(
                f"Initialization failed: {type(exc).__name__}"
            )
            return 2

        print(f"Initialization result: {result}")
        return 2 if result in {"busy", "error"} else 0

    if args.command == "resolve":
        if args.transaction_id != args.confirm_transaction_id:
            print(
                "Transaction resolution refused: "
                "the confirmation ID does not match."
            )
            return 2

        try:
            result = BackupRunner(config).resolve_transaction(
                args.transaction_id,
                args.action,
            )
        except (
            NeedsOperatorError,
            TransactionError,
            StorageIdentityError,
            StorageOperationError,
        ) as exc:
            print(f"Transaction resolution failed: {exc}")
            return 2
        except Exception as exc:
            print(
                f"Transaction resolution failed: {type(exc).__name__}"
            )
            return 2

        print(f"Transaction resolution result: {result}")
        return 2 if result in {"busy", "error"} else 0

    if args.command == "verify":
        try:
            return _verify(config, Slot(args.slot))
        except (
            StorageIdentityError,
            StorageOperationError,
            VerificationError,
        ) as exc:
            print(f"Verification failed: {exc}")
            return 1

    if args.command == "restore":
        verifier = EncryptedBackupVerifier(
            VerificationConfig(
                device_udid=config.device_udid,
                keyring_service=config.keyring_service,
                secret_tool=config.secret_tool,
            )
        )
        restorer = BackupRestorer(config, verifier)

        try:
            if args.slot is not None:
                if not args.expected_generation_uuid:
                    print(
                        "Restore refused: --expected-generation-uuid is "
                        "required before listing can authorize a restore."
                    )
                    return 2
                try:
                    uuid.UUID(args.expected_generation_uuid)
                except (ValueError, AttributeError):
                    print(
                        "Restore refused: --expected-generation-uuid "
                        "must be a UUID."
                    )
                    return 2

                if (
                    not args.target_udid
                    or not args.confirm_target_udid
                    or args.target_udid != args.confirm_target_udid
                ):
                    print(
                        "Restore refused: supply matching --target-udid "
                        "and --confirm-target-udid before listing."
                    )
                    return 2

            available = restorer.list_accepted_backups()
            print(
                json.dumps(
                    {"available_backups": available},
                    indent=2,
                    sort_keys=True,
                )
            )
            accepted = [
                item for item in available
                if item.get("accepted") is True
            ]

            if args.slot is None:
                if not accepted:
                    print(
                        "No accepted PAYLOAD_AUDIT backup is currently "
                        "available for restore."
                    )
                elif len(accepted) == 1:
                    print(
                        "Only one accepted backup is available. Choose "
                        "its slot explicitly and add --confirm-only-backup."
                    )
                else:
                    print(
                        "No restore started. Choose the latest or previous "
                        "accepted slot explicitly with --slot A or --slot B."
                    )
                return 2

            selected = next(
                (
                    item for item in available
                    if item.get("slot") == args.slot
                ),
                None,
            )
            if selected is None or selected.get("accepted") is not True:
                print(
                    "Restore refused: the requested slot is not an "
                    "accepted restore-ready backup."
                )
                return 2

            if len(accepted) == 1 and not args.confirm_only_backup:
                print(
                    "Only one accepted backup is available. Re-run "
                    "with --confirm-only-backup to confirm."
                )
                return 2

            if not args.expected_generation_uuid:
                print(
                    "Restore refused: --expected-generation-uuid is "
                    "required to start a restore. Run restore without "
                    "--slot to list accepted backups and their UUIDs."
                )
                return 2

            if not args.target_udid or not args.confirm_target_udid:
                print(
                    "Supply --target-udid and --confirm-target-udid "
                    "to authorize the selected restore."
                )
                return 2

            print(
                f"Restoring explicitly selected accepted backup slot "
                f"{args.slot} to {args.target_udid}. "
                "The target iPhone's data will be replaced."
            )
            restorer.restore(
                Slot(args.slot),
                expected_generation_uuid=args.expected_generation_uuid,
                target_udid=args.target_udid,
                confirmed_target_udid=args.confirm_target_udid,
                confirm_only_backup=args.confirm_only_backup,
                available_slots=available,
            )
        except RestoreError as exc:
            print(f"Restore failed: {exc}")
            return 1

        print(
            "Restore command completed. Physical restore and "
            "post-restore validation remain untested."
        )
        return 0

    logger = _configure_logging()
    result = BackupRunner(config, logger=logger).run_once()
    logger.info("run result: %s", result)
    return _run_exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
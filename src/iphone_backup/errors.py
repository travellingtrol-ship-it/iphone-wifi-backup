"""Central classification of runner failures for retry and operator outcomes."""

from __future__ import annotations


def classify_error(exc: BaseException) -> str:
    """Return retryable, needs_operator or permanent for a runner exception."""
    from .adoption import AdoptionError
    from .backup_tool import BackupToolError, LowBatteryError, LowSpaceError
    from .device_discovery import DeviceDiscoveryError
    from .generation import GenerationError
    from .storage import StorageIdentityError, StorageOperationError
    from .transaction import NeedsOperatorError, TransactionError
    from .verification import VerificationError

    if isinstance(exc, NeedsOperatorError):
        return "needs_operator"
    if isinstance(exc, TransactionError):
        return "needs_operator"
    if isinstance(exc, (StorageIdentityError, StorageOperationError, DeviceDiscoveryError, LowBatteryError, LowSpaceError, OSError)):
        return "retryable"
    if isinstance(exc, (VerificationError, BackupToolError, GenerationError, AdoptionError)):
        return "permanent"
    return "permanent"

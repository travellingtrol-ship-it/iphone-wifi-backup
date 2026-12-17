"""Storage thresholds and stale-full-backup alert decisions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .models import PersistentState
from .scheduler import daily_alert_allowed, full_backup_overdue


GIB = 1024**3


@dataclass(frozen=True)
class StorageAssessment:
    free_bytes: int
    proceed: bool
    warning: bool
    alert_due: bool
    reason: str


@dataclass(frozen=True)
class FullBackupAssessment:
    overdue: bool
    alert_due: bool
    reason: str


def assess_storage(
    free_bytes: int,
    state: PersistentState,
    now: datetime,
    timezone_name: str,
    *,
    min_free_bytes: int = 50 * GIB,
    alert_free_bytes: int = 100 * GIB,
) -> StorageAssessment:
    if free_bytes < 0:
        raise ValueError("free_bytes cannot be negative")
    if free_bytes < min_free_bytes:
        return StorageAssessment(
            free_bytes=free_bytes,
            proceed=False,
            warning=True,
            alert_due=daily_alert_allowed(state.last_storage_alert_at, now, timezone_name),
            reason=f"below the configured {min_free_bytes / GIB:g} GiB safety reserve; postpone backup",
        )
    if free_bytes < alert_free_bytes:
        return StorageAssessment(
            free_bytes=free_bytes,
            proceed=True,
            warning=True,
            alert_due=daily_alert_allowed(state.last_storage_alert_at, now, timezone_name),
            reason=f"between the configured {min_free_bytes / GIB:g} GiB reserve and {alert_free_bytes / GIB:g} GiB alert threshold; backup may proceed with warning",
        )
    return StorageAssessment(
        free_bytes=free_bytes,
        proceed=True,
        warning=False,
        alert_due=False,
        reason=f"at least the configured {alert_free_bytes / GIB:g} GiB alert threshold is free",
    )


def assess_full_backup_age(
    state: PersistentState,
    now: datetime,
    timezone_name: str,
) -> FullBackupAssessment:
    overdue = full_backup_overdue(state.scheduler, now)
    due = overdue and daily_alert_allowed(state.last_full_backup_alert_at, now, timezone_name)
    return FullBackupAssessment(
        overdue=overdue,
        alert_due=due,
        reason="more than ten days since the last successful full backup" if overdue else "full backup age is within policy",
    )

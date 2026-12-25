"""Storage thresholds and stale-full-backup alert decisions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .models import PersistentState
from .scheduler import SchedulerPolicy, full_backup_overdue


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


@dataclass(frozen=True)
class NoVerifiedBackupAssessment:
    overdue: bool
    alert_due: bool
    days_since: int | None
    reason: str


def assess_no_verified_backup(state: PersistentState, now: datetime, *, max_days: int = 10) -> NoVerifiedBackupAssessment:
    last = state.scheduler.last_success_at
    if last is None:
        return NoVerifiedBackupAssessment(True, True, None, "no successful verified backup recorded")
    elapsed = now - last
    days = elapsed.days
    overdue = elapsed > timedelta(days=max_days)
    return NoVerifiedBackupAssessment(overdue, overdue, days, f"{days} days since the last successful verified backup")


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
            alert_due=True,
            reason=f"below the configured {min_free_bytes / GIB:g} GiB safety reserve; postpone backup",
        )
    if free_bytes < alert_free_bytes:
        return StorageAssessment(
            free_bytes=free_bytes,
            proceed=True,
            warning=True,
            alert_due=True,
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
    *,
    full_interval_months: int = 3,
) -> FullBackupAssessment:
    overdue = full_backup_overdue(
        state.scheduler, now,
        SchedulerPolicy(full_interval_months=full_interval_months),
    )
    due = overdue
    return FullBackupAssessment(
        overdue=overdue,
        alert_due=due,
        reason="full refresh is overdue beyond the fourteen-day grace period after its due date" if overdue else "full backup age is within policy",
    )

"""Storage thresholds and stale-successful-backup alert decisions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .models import PersistentState


GIB = 1024**3


@dataclass(frozen=True)
class StorageAssessment:
    free_bytes: int
    proceed: bool
    warning: bool
    alert_due: bool
    reason: str


@dataclass(frozen=True)
class BackupAgeAssessment:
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


@dataclass(frozen=True)
class FullRefreshAssessment:
    overdue_slots: tuple[str, ...]
    alert_due: bool
    reason: str


def assess_full_refresh(
    state: PersistentState,
    now: datetime,
    baselines: dict[str, datetime],
    *,
    alert_after: timedelta = timedelta(days=101),
) -> FullRefreshAssessment:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    overdue = []
    for slot, last_full in (
        ("A", state.scheduler.last_full_a_at),
        ("B", state.scheduler.last_full_b_at),
    ):
        reference = last_full or baselines.get(slot)
        if reference is None:
            continue
        if reference.tzinfo is None or reference.utcoffset() is None:
            raise ValueError("full-refresh baseline must be timezone-aware")
        if now.astimezone(timezone.utc) - reference.astimezone(timezone.utc) > alert_after:
            overdue.append(slot)
    if overdue:
        reason = "quarterly full refresh materially overdue for slot(s): " + ", ".join(overdue)
    else:
        reason = "both A/B full-refresh ages are within the 101-day tolerance"
    return FullRefreshAssessment(tuple(overdue), bool(overdue), reason)


def assess_backup_age(
    state: PersistentState,
    now: datetime,
    *,
    baseline_at: datetime | None = None,
    alert_after: timedelta = timedelta(days=10),
) -> BackupAgeAssessment:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    last_success = state.scheduler.last_success_at or baseline_at
    if last_success is None:
        overdue = False
        reason = "the ten-day backup-age baseline has not yet been initialized"
    else:
        if last_success.tzinfo is None or last_success.utcoffset() is None:
            raise ValueError("backup-age baseline must be timezone-aware")
        overdue = now.astimezone(timezone.utc) - last_success.astimezone(timezone.utc) > alert_after
        reason = (
            "more than ten days since the last successful backup"
            if state.scheduler.last_success_at and overdue
            else "no successful backup has been recorded for more than ten days"
            if overdue
            else "last successful backup or initial baseline is within the ten-day limit"
        )
    return BackupAgeAssessment(overdue=overdue, alert_due=overdue, reason=reason)

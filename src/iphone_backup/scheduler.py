"""Five-day A/B cadence and staggered quarterly full-refresh policy."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo

from .models import PersistentState, SchedulerState, Slot


@dataclass(frozen=True)
class SchedulerPolicy:
    backup_interval: timedelta = timedelta(days=5)
    full_interval_months: int = 3
    full_stagger: timedelta = timedelta(days=5)
    full_backup_alert_after: timedelta = timedelta(days=14)

    def __post_init__(self) -> None:
        if self.backup_interval.total_seconds() <= 0:
            raise ValueError("backup interval must be positive")
        if self.full_interval_months <= 0:
            raise ValueError("full interval must be positive")
        if self.full_stagger.total_seconds() <= 0:
            raise ValueError("full stagger must be positive")
        if self.full_backup_alert_after.total_seconds() <= 0:
            raise ValueError("full-backup alert interval must be positive")


@dataclass(frozen=True)
class BackupPlan:
    slot: Slot
    due: bool
    full: bool
    due_at: datetime | None
    reason: str


def add_calendar_months(value: datetime, months: int) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    month_index = value.year * 12 + value.month - 1 + months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def next_slot(state: SchedulerState) -> Slot:
    if state.pending_slot is not None:
        return state.pending_slot
    if state.bootstrap_completed_at is None:
        if state.last_full_a_at is None:
            return Slot.A
        if state.last_full_b_at is None:
            return Slot.B
    if state.last_full_a_at is None:
        return Slot.A
    return Slot.B if state.last_slot is Slot.A else Slot.A


def full_refresh_due(state: SchedulerState, slot: Slot, now: datetime, policy: SchedulerPolicy) -> bool:
    if slot is Slot.A:
        return state.last_full_a_at is None or now >= add_calendar_months(
            state.last_full_a_at, policy.full_interval_months
        )
    if state.last_full_a_at is None:
        return False
    b_due_at = state.last_full_a_at + policy.full_stagger
    return now >= b_due_at and (
        state.last_full_b_at is None or state.last_full_b_at < b_due_at
    )


def plan_next_backup(
    state: SchedulerState,
    now: datetime,
    policy: SchedulerPolicy = SchedulerPolicy(),
) -> BackupPlan:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    now = now.astimezone(timezone.utc)
    slot = next_slot(state)
    due_at = state.last_success_at + policy.backup_interval if state.last_success_at else None
    bootstrap_second_due = (
        state.bootstrap_completed_at is None
        and state.last_full_a_at is not None
        and state.last_full_b_at is None
    )
    if due_at is not None and now < due_at and not bootstrap_second_due:
        return BackupPlan(slot, False, False, due_at, "five-day interval has not elapsed")
    full = full_refresh_due(state, slot, now, policy) or bootstrap_second_due
    return BackupPlan(
        slot=slot,
        due=True,
        full=full,
        due_at=due_at,
        reason="quarterly full refresh due" if full else "regular incremental backup due",
    )


def set_pending_slot(state: SchedulerState, slot: Slot) -> SchedulerState:
    """Persist the chosen slot before attempting discovery or transfer."""
    return replace(state, pending_slot=slot)


def full_backup_overdue(
    state: SchedulerState,
    now: datetime,
    policy: SchedulerPolicy = SchedulerPolicy(),
) -> bool:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    now = now.astimezone(timezone.utc)
    if state.last_full_a_at is None:
        return True
    due_times = [add_calendar_months(state.last_full_a_at, policy.full_interval_months)]
    if state.last_full_b_at is None:
        due_times.append(state.last_full_a_at + policy.full_stagger)
    else:
        b_due = state.last_full_a_at + policy.full_stagger
        if state.last_full_b_at < b_due:
            due_times.append(b_due)
        due_times.append(add_calendar_months(state.last_full_b_at, policy.full_interval_months))
    return now >= min(due_times) + policy.full_backup_alert_after


def daily_alert_allowed(last_alert_at: datetime | None, now: datetime, timezone_name: str) -> bool:
    """One alert per local calendar day, shared by all delivery channels."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    if last_alert_at is None:
        return True
    if last_alert_at.tzinfo is None or last_alert_at.utcoffset() is None:
        raise ValueError("last alert timestamp must be timezone-aware")
    zone = ZoneInfo(timezone_name)
    return last_alert_at.astimezone(zone).date() != now.astimezone(zone).date()

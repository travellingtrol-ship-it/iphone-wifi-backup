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


def _next_anchor_date(anchor: datetime, completed_at: datetime, months: int) -> datetime:
    """Return the next fixed-grid date after the last completed Full A."""
    step = 1
    due = add_calendar_months(anchor, months * step)
    while due <= completed_at:
        step += 1
        due = add_calendar_months(anchor, months * step)
    return due


def next_full_a_due_at(state: SchedulerState, policy: SchedulerPolicy) -> datetime | None:
    if state.last_full_a_at is None:
        return None
    anchor = state.full_a_anchor_at or state.last_full_a_at
    return _next_anchor_date(anchor, state.last_full_a_at, policy.full_interval_months)


def full_b_due_at(state: SchedulerState, policy: SchedulerPolicy) -> datetime | None:
    if state.last_full_a_at is None:
        return None
    if state.last_full_b_at is not None and state.last_full_b_at >= state.last_full_a_at:
        return None
    return state.last_full_a_at + policy.full_stagger


def full_refresh_due(state: SchedulerState, slot: Slot, now: datetime, policy: SchedulerPolicy) -> bool:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    now = now.astimezone(timezone.utc)
    if slot is Slot.A:
        if state.last_full_a_at is None:
            return True
        due_at = next_full_a_due_at(state, policy)
        return due_at is not None and now >= due_at
    due_at = full_b_due_at(state, policy)
    return due_at is not None and now >= due_at


def plan_next_backup(
    state: SchedulerState,
    now: datetime,
    policy: SchedulerPolicy = SchedulerPolicy(),
) -> BackupPlan:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")
    now = now.astimezone(timezone.utc)
    due_at = state.last_success_at + policy.backup_interval if state.last_success_at else None
    bootstrap_second_due = (
        state.bootstrap_completed_at is None
        and state.last_full_a_at is not None
        and state.last_full_b_at is None
    )
    a_due_at = next_full_a_due_at(state, policy)
    b_due_at = full_b_due_at(state, policy)

    # A failed or postponed attempt owns its slot until it is accepted. Do not
    # let a newly due full refresh in the other slot overtake that WIP retry.
    if state.pending_slot is not None:
        slot = state.pending_slot
        full = (
            (slot is Slot.A and (state.last_full_a_at is None or (a_due_at is not None and now >= a_due_at)))
            or (slot is Slot.B and (bootstrap_second_due or (b_due_at is not None and now >= b_due_at)))
        )
        pending_due_at = (
            a_due_at if slot is Slot.A and full and a_due_at is not None
            else b_due_at if slot is Slot.B and full and b_due_at is not None
            else due_at
        )
        return BackupPlan(slot, True, full, pending_due_at, "retry pending slot")

    # A quarterly Full A is anchored to its original calendar grid and is not
    # delayed by the ordinary five-day incremental interval.
    if state.last_full_a_at is None:
        return BackupPlan(Slot.A, True, True, due_at, "initial Full A due")
    if a_due_at is not None and now >= a_due_at:
        return BackupPlan(Slot.A, True, True, a_due_at, "fixed-grid quarterly Full A due")
    if bootstrap_second_due:
        return BackupPlan(Slot.B, True, True, None, "immediate bootstrap Full B")
    if b_due_at is not None and now >= b_due_at:
        return BackupPlan(Slot.B, True, True, b_due_at, "Full B due five days after Full A")
    if due_at is not None and now < due_at:
        future_fulls = []
        if a_due_at is not None and a_due_at > now:
            future_fulls.append((a_due_at, Slot.A, "fixed-grid quarterly Full A scheduled"))
        if b_due_at is not None and b_due_at > now:
            future_fulls.append((b_due_at, Slot.B, "Full B scheduled five days after Full A"))
        if future_fulls:
            full_due, full_slot, reason = min(future_fulls, key=lambda item: (item[0], 0 if item[1] is Slot.A else 1))
            if full_due <= due_at:
                return BackupPlan(full_slot, False, True, full_due, reason)
        return BackupPlan(next_slot(state), False, False, due_at, "backup interval has not elapsed")
    return BackupPlan(
        slot=next_slot(state),
        due=True,
        full=False,
        due_at=due_at,
        reason="regular incremental backup due",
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
    due_times = [next_full_a_due_at(state, policy)]
    b_due = full_b_due_at(state, policy)
    if b_due is not None:
        due_times.append(b_due)
    due_times = [value for value in due_times if value is not None]
    return bool(due_times) and now >= min(due_times) + policy.full_backup_alert_after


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

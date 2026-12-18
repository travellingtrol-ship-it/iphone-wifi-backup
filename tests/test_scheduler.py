from datetime import datetime, timedelta, timezone

import pytest

from iphone_backup.models import SchedulerState, Slot
from iphone_backup.scheduler import (
    add_calendar_months,
    daily_alert_allowed,
    full_backup_overdue,
    plan_next_backup,
    set_pending_slot,
)


def dt(day: int, month: int = 12) -> datetime:
    return datetime(2026, month, day, 12, 0, tzinfo=timezone.utc)


def test_first_run_is_full_a() -> None:
    plan = plan_next_backup(SchedulerState(), dt(16))
    assert plan.due
    assert plan.slot is Slot.A
    assert plan.full


def test_after_full_a_next_slot_is_incremental_b_until_stagger_date() -> None:
    state = SchedulerState(
        last_success_at=dt(16),
        last_full_a_at=dt(16),
        last_slot=Slot.A,
    )
    before = plan_next_backup(state, dt(20))
    assert not before.due
    due = plan_next_backup(state, dt(21))
    assert due.due
    assert due.slot is Slot.B
    assert due.full


def test_full_a_repeats_after_three_calendar_months() -> None:
    start = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    assert add_calendar_months(start, 3) == datetime(2026, 4, 30, 12, 0, tzinfo=timezone.utc)
    state = SchedulerState(
        last_success_at=start + timedelta(days=5),
        last_full_a_at=start,
        last_full_b_at=start + timedelta(days=5),
        last_slot=Slot.B,
    )
    due = plan_next_backup(state, datetime(2026, 4, 30, 12, 0, tzinfo=timezone.utc))
    assert due.slot is Slot.A
    assert due.full


def test_pending_slot_is_retried_after_missed_device_window() -> None:
    state = SchedulerState(
        last_success_at=dt(1),
        last_full_a_at=dt(1),
        last_slot=Slot.A,
        pending_slot=Slot.B,
    )
    plan = plan_next_backup(state, dt(20))
    assert plan.slot is Slot.B
    assert plan.due


def test_success_interval_is_measured_from_last_success() -> None:
    state = SchedulerState(
        last_success_at=dt(10),
        last_full_a_at=dt(1),
        last_slot=Slot.B,
    )
    assert not plan_next_backup(state, dt(14)).due
    assert plan_next_backup(state, dt(15)).due


def test_full_refresh_warning_is_separate_and_strictly_after_101_days() -> None:
    state = SchedulerState(last_full_a_at=dt(1))
    assert not full_backup_overdue(state, dt(1) + timedelta(days=101))
    assert full_backup_overdue(state, dt(1) + timedelta(days=102))


def test_unknown_full_refresh_uses_a_persisted_slot_baseline() -> None:
    state = SchedulerState()
    baselines = {"A": dt(1), "B": dt(6)}
    assert not full_backup_overdue(state, dt(1) + timedelta(days=101), baselines=baselines)
    assert full_backup_overdue(state, dt(1) + timedelta(days=102), baselines=baselines)


def test_daily_alert_throttle_uses_local_calendar_day() -> None:
    previous = datetime(2026, 12, 16, 22, 30, tzinfo=timezone.utc)
    same_local_day = datetime(2026, 12, 16, 21, 30, tzinfo=timezone.utc)
    next_local_day = datetime(2026, 12, 16, 23, 30, tzinfo=timezone.utc)
    assert not daily_alert_allowed(previous, same_local_day, "Europe/Brussels")
    assert daily_alert_allowed(previous, next_local_day, "Europe/Brussels")


def test_naive_current_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        plan_next_backup(SchedulerState(), datetime(2026, 12, 16, 12, 0))


def test_set_pending_slot_preserves_success_history() -> None:
    state = SchedulerState(last_success_at=dt(1), last_slot=Slot.A)
    updated = set_pending_slot(state, Slot.B)
    assert updated.pending_slot is Slot.B
    assert updated.last_success_at == state.last_success_at
    assert updated.last_slot is Slot.A

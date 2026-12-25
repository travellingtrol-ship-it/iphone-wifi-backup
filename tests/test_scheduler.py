from datetime import datetime, timedelta, timezone

import pytest

from iphone_backup.models import SchedulerState, Slot
from iphone_backup.scheduler import (
    add_calendar_months,
    daily_alert_allowed,
    full_backup_overdue,
    full_refresh_due,
    plan_next_backup,
    SchedulerPolicy,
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
        bootstrap_completed_at=dt(16),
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


def test_bootstrap_full_b_is_immediate_and_does_not_repeat_five_days_later() -> None:
    bootstrap_a = SchedulerState(
        last_success_at=dt(16),
        last_full_a_at=dt(16),
        last_slot=Slot.A,
    )
    immediate_b = plan_next_backup(bootstrap_a, dt(16))
    assert immediate_b.due and immediate_b.full and immediate_b.slot is Slot.B

    completed_bootstrap = SchedulerState(
        last_success_at=dt(16),
        last_full_a_at=dt(16),
        last_full_b_at=dt(16),
        last_slot=Slot.B,
        bootstrap_completed_at=dt(16),
        full_a_anchor_at=dt(16),
    )
    day_six = plan_next_backup(completed_bootstrap, dt(21))
    assert day_six.due and day_six.slot is Slot.A and not day_six.full


def test_quarterly_full_a_grid_does_not_drift_when_refresh_is_late() -> None:
    anchor = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    delayed_a = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)
    state = SchedulerState(
        last_success_at=datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc),
        last_full_a_at=delayed_a,
        last_full_b_at=datetime(2026, 2, 5, 12, 0, tzinfo=timezone.utc),
        last_slot=Slot.A,
        full_a_anchor_at=anchor,
        bootstrap_completed_at=anchor,
    )
    assert not full_refresh_due(state, Slot.A, datetime(2026, 7, 30, 12, 0, tzinfo=timezone.utc), SchedulerPolicy())
    assert full_refresh_due(state, Slot.A, datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc), __import__("iphone_backup.scheduler", fromlist=["SchedulerPolicy"]).SchedulerPolicy())
    # B is staggered from the actual completion timestamp, not the missed grid date.
    assert full_refresh_due(state, Slot.B, datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc), __import__("iphone_backup.scheduler", fromlist=["SchedulerPolicy"]).SchedulerPolicy())


def test_future_full_a_precedes_later_five_day_incremental_due_date() -> None:
    anchor = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    delayed_a = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)
    last_success = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
    state = SchedulerState(
        last_success_at=last_success,
        last_full_a_at=delayed_a,
        last_full_b_at=datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc),
        last_slot=Slot.B,
        full_a_anchor_at=anchor,
        bootstrap_completed_at=anchor,
    )
    plan = plan_next_backup(state, datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc))
    assert not plan.due
    assert plan.full and plan.slot is Slot.A
    assert plan.due_at == datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc)


def test_pending_wip_slot_is_not_overtaken_by_full_refresh_in_other_slot() -> None:
    now = dt(25)
    state = SchedulerState(
        last_success_at=now - timedelta(days=5),
        last_full_a_at=now - timedelta(days=10),
        last_full_b_at=now - timedelta(days=20),
        last_slot=Slot.B,
        pending_slot=Slot.A,
        bootstrap_completed_at=now - timedelta(days=20),
    )
    plan = plan_next_backup(state, now)
    assert plan.due
    assert plan.slot is Slot.A
    assert not plan.full  # runner upgrades an unaccepted/WIP target to a full replacement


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
        last_full_b_at=dt(1),
        last_slot=Slot.B,
        bootstrap_completed_at=dt(1),
    )
    assert not plan_next_backup(state, dt(14)).due
    assert plan_next_backup(state, dt(15)).due


def test_full_backup_alert_waits_fourteen_days_after_staggered_due_date() -> None:
    state = SchedulerState(last_full_a_at=dt(1))
    assert not full_backup_overdue(state, dt(19))
    assert full_backup_overdue(state, dt(21))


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



def test_pending_slot_precedes_first_full_a_default() -> None:
    state = SchedulerState(pending_slot=Slot.B)
    plan = plan_next_backup(state, dt(16))
    assert plan.slot is Slot.B

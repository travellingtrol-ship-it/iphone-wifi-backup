from datetime import datetime, timedelta, timezone

from iphone_backup.models import PersistentState, SchedulerState
from iphone_backup.monitor import GIB, assess_backup_age, assess_storage


def now() -> datetime:
    return datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)


def test_storage_below_50_gib_postpones_and_alerts() -> None:
    result = assess_storage(49 * GIB, PersistentState(), now(), "Europe/Brussels")
    assert not result.proceed
    assert result.warning
    assert result.alert_due


def test_storage_between_50_and_100_gib_proceeds_with_alert() -> None:
    result = assess_storage(75 * GIB, PersistentState(), now(), "Europe/Brussels")
    assert result.proceed
    assert result.warning
    assert result.alert_due


def test_storage_at_100_gib_has_no_alert() -> None:
    result = assess_storage(100 * GIB, PersistentState(), now(), "Europe/Brussels")
    assert result.proceed
    assert not result.warning
    assert not result.alert_due


def test_storage_assessment_reports_condition_independent_of_delivery_throttle() -> None:
    previous = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
    state = PersistentState(last_storage_alert_at=previous)
    result = assess_storage(75 * GIB, state, now(), "Europe/Brussels")
    assert result.alert_due


def test_backup_age_alert_after_ten_days_without_any_success() -> None:
    state = PersistentState(scheduler=SchedulerState(
        last_success_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
        last_full_a_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    ))
    result = assess_backup_age(state, now())
    assert result.overdue
    assert result.alert_due


def test_storage_thresholds_are_configurable() -> None:
    result = assess_storage(
        60 * GIB,
        PersistentState(),
        now(),
        "Europe/Brussels",
        min_free_bytes=40 * GIB,
        alert_free_bytes=80 * GIB,
    )
    assert result.proceed
    assert result.warning
    assert result.alert_due


def test_custom_minimum_reserve_postpones_backup() -> None:
    result = assess_storage(
        60 * GIB,
        PersistentState(),
        now(),
        "Europe/Brussels",
        min_free_bytes=70 * GIB,
        alert_free_bytes=100 * GIB,
    )
    assert not result.proceed
    assert result.alert_due



def test_recent_incremental_success_resets_backup_age_warning_even_if_full_is_old() -> None:
    state = PersistentState(scheduler=SchedulerState(
        last_success_at=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        last_full_a_at=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
        last_full_b_at=datetime(2026, 9, 6, 12, 0, tzinfo=timezone.utc),
    ))
    result = assess_backup_age(state, now())
    assert not result.overdue
    assert not result.alert_due


def test_no_recorded_success_is_reported_after_ten_days_from_initial_baseline() -> None:
    baseline = now() - timedelta(days=11)
    result = assess_backup_age(PersistentState(), now(), baseline_at=baseline)
    assert result.overdue
    assert result.alert_due


def test_new_installation_gets_ten_days_before_first_backup_warning() -> None:
    result = assess_backup_age(PersistentState(), now(), baseline_at=now())
    assert not result.overdue
    assert not result.alert_due

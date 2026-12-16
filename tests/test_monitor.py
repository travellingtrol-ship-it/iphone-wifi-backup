from datetime import datetime, timezone

from iphone_backup.models import PersistentState, SchedulerState
from iphone_backup.monitor import GIB, assess_full_backup_age, assess_storage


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


def test_storage_alert_uses_shared_daily_timestamp() -> None:
    previous = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
    state = PersistentState(last_storage_alert_at=previous)
    result = assess_storage(75 * GIB, state, now(), "Europe/Brussels")
    assert not result.alert_due


def test_full_backup_alert_after_ten_days() -> None:
    state = PersistentState(scheduler=SchedulerState(
        last_success_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
        last_full_a_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    ))
    result = assess_full_backup_age(state, now(), "Europe/Brussels")
    assert result.overdue
    assert result.alert_due

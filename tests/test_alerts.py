from datetime import datetime, timezone
from pathlib import Path

from iphone_backup.alerts import AlertService
from iphone_backup.models import PersistentState, SchedulerState
from iphone_backup.notifications import ChannelResult
from iphone_backup.state_store import StateStore


class FakeDispatcher:
    def __init__(self):
        self.sent = []

    def send(self, notification):
        self.sent.append(notification)
        return [ChannelResult("email", True), ChannelResult("iphone", True)]


def test_storage_alert_is_throttled_once_per_local_day(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.save(PersistentState(), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    first = alerts.storage_alert(75 * 1024**3, now)
    second = alerts.storage_alert(70 * 1024**3, now)

    assert len(first) == 2
    assert second == []
    assert len(dispatcher.sent) == 1
    assert store.load().last_storage_alert_at == now


def test_full_backup_alert_uses_shared_daily_throttle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(
            last_success_at=old,
            last_full_a_at=old,
        )
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    assert len(alerts.full_backup_age_alert(now)) == 2
    assert alerts.full_backup_age_alert(now) == []
    assert len(dispatcher.sent) == 1
    assert store.load().last_full_backup_alert_at == now


def test_storage_and_full_backup_conditions_share_one_daily_notification(
    tmp_path: Path,
) -> None:
    store = StateStore(tmp_path / "state.json")
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(
            last_success_at=old,
            last_full_a_at=old,
        )
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    sent = alerts.daily_alert(75 * 1024**3, now)

    assert len(sent) == 2
    assert len(dispatcher.sent) == 1
    assert "Storage:" in dispatcher.sent[0].body
    assert "Full backup:" in dispatcher.sent[0].body
    assert store.load().last_storage_alert_at == now
    assert store.load().last_full_backup_alert_at == now
    assert alerts.storage_alert(70 * 1024**3, now) == []
    assert alerts.full_backup_age_alert(now) == []


def test_all_channel_failures_do_not_consume_daily_alert_allowance(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.save(PersistentState(), expected_revision=None)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    class FailedDispatcher:
        def send(self, notification):
            return [ChannelResult("email", False, "offline"), ChannelResult("iphone", False, "offline")]

    failed = AlertService(store, FailedDispatcher(), timezone_name="Europe/Brussels")
    results = failed.daily_alert(75 * 1024**3, now)
    assert results and not any(item.delivered for item in results)
    assert store.load().last_storage_alert_at is None

    dispatcher = FakeDispatcher()
    retry = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    results = retry.daily_alert(75 * 1024**3, now)
    assert len(results) == 2
    assert len(dispatcher.sent) == 1
    assert store.load().last_storage_alert_at == now

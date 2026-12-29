from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from iphone_backup.alerts import AlertService
from iphone_backup.models import PersistentState, SchedulerState
from iphone_backup.notifications import ChannelResult, Notification
from iphone_backup.state_store import StateStore
from tests.test_state_store import make_store_config


class FakeDispatcher:
    def __init__(self):
        self.sent = []

    def send(self, notification, *, channels=None):
        self.sent.append((notification, channels))
        selected = channels or {"email", "iphone"}
        return [ChannelResult(name, True) for name in ("email", "iphone") if name in selected]


def test_storage_alert_is_throttled_once_per_local_day(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    first = alerts.storage_alert(75 * 1024**3, now)
    second = alerts.storage_alert(70 * 1024**3, now)

    assert len(first) == 2
    assert second == []
    assert len(dispatcher.sent) == 1
    assert store.load().last_storage_alert_at == now


def test_full_backup_age_alert_uses_configured_full_interval(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    last_a = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    last_b = last_a + timedelta(days=5)
    now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(
            last_success_at=last_b,
            last_full_a_at=last_a,
            last_full_b_at=last_b,
        )
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(
        store, dispatcher, timezone_name="Europe/Brussels",
        full_interval_months=6,
    )
    assert alerts.full_backup_age_alert(now) == []
    assert dispatcher.sent == []


def test_no_verified_backup_uses_full_elapsed_duration_not_truncated_days(tmp_path: Path) -> None:
    from iphone_backup.monitor import assess_no_verified_backup

    last = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    now = last + timedelta(days=10, hours=23)
    state = PersistentState(scheduler=SchedulerState(last_success_at=last))
    assessment = assess_no_verified_backup(state, now, max_days=10)
    assert assessment.days_since == 10
    assert assessment.overdue is True


def test_full_backup_alert_uses_shared_daily_throttle(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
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
    store = StateStore(make_store_config(tmp_path))
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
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
    assert "Storage:" in dispatcher.sent[0][0].body
    assert "Full backup:" in dispatcher.sent[0][0].body
    assert store.load().last_storage_alert_at is None
    assert store.load().last_full_backup_alert_at is None
    assert len(alerts.storage_alert(70 * 1024**3, now)) == 2
    assert len(alerts.full_backup_age_alert(now)) == 2


def test_all_channel_failures_do_not_consume_daily_alert_allowance(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    class FailedDispatcher:
        def send(self, notification, *, channels=None):
            selected = channels or {"email", "iphone"}
            return [ChannelResult(name, False, "offline") for name in ("email", "iphone") if name in selected]

    failed = AlertService(store, FailedDispatcher(), timezone_name="Europe/Brussels")
    results = failed.daily_alert(75 * 1024**3, now)
    assert results and not any(item.delivered for item in results)
    assert store.load().last_storage_alert_at is None

    dispatcher = FakeDispatcher()
    retry = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    results = retry.daily_alert(75 * 1024**3, now)
    assert len(results) == 2
    assert len(dispatcher.sent) == 1
    assert store.load().last_storage_alert_at is None


def test_alert_retries_only_the_channel_that_failed_today(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    class PartialDispatcher:
        def __init__(self):
            self.calls = []
        def send(self, notification, *, channels=None):
            self.calls.append(set(channels or ()))
            results = []
            if "email" in (channels or set()):
                results.append(ChannelResult("email", True))
            if "iphone" in (channels or set()):
                results.append(ChannelResult("iphone", False, "offline"))
            return results

    dispatcher = PartialDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    first = alerts.daily_alert(75 * 1024**3, now)
    second = alerts.daily_alert(75 * 1024**3, now)

    assert [item.channel for item in first if item is not None] == ["email", "iphone"]
    assert [item.channel for item in second] == ["iphone"]
    assert dispatcher.calls == [{"email", "iphone"}, {"iphone"}]
    assert alerts._type_channels_due_today("maintenance", now) == {"iphone"}


def test_malformed_alert_quota_state_does_not_raise_or_block_backup_retry(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    (store.config.coordinator_directory / "alert-quota.json").write_text("{}", encoding="utf-8")
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    assert alerts.send_typed_alert(
        "repeated_failure",
        Notification("Backup retry", "Retry remains eligible", 4),
        datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
    ) == []
    assert dispatcher.sent == []


def test_alert_delivery_state_rejects_symlink(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    outside = store.config.coordinator_directory / "outside.json"
    outside.write_text('{"schema_version": 1, "email": null, "iphone": null}')
    delivery_path = store.config.coordinator_directory / "alert-delivery.json"
    delivery_path.symlink_to(outside)
    alerts = AlertService(store, FakeDispatcher(), timezone_name="Europe/Brussels")

    with pytest.raises(RuntimeError, match="single-link regular file"):
        alerts._channels_due_today(datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc))


def test_alert_event_record_preserves_fallback_warning(tmp_path: Path) -> None:
    warning = "non-target slot B needs attention: damaged"
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(last_fallback_warning=warning), expected_revision=None)
    alerts = AlertService(store, FakeDispatcher(), timezone_name="Europe/Brussels")

    alerts._record_event(
        datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc),
        storage_due=False,
        full_due=False,
    )

    assert store.load().last_fallback_warning == warning

def test_fallback_alert_ignores_overdue_daily_throttle_and_does_not_consume_it(tmp_path: Path) -> None:
    store=StateStore(make_store_config(tmp_path)); old=datetime(2026,12,1,12,0,tzinfo=timezone.utc); now=datetime(2026,12,23,12,0,tzinfo=timezone.utc)
    store.save(PersistentState(scheduler=SchedulerState(last_success_at=old,last_full_a_at=old)),expected_revision=None)
    dispatcher=FakeDispatcher(); alerts=AlertService(store,dispatcher,timezone_name="Europe/Brussels")
    assert len(alerts.daily_alert(75*1024**3,now))==2
    fallback=alerts.fallback_warning_alert("slot B needs attention",now)
    assert len(fallback)==2 and len(dispatcher.sent)==2
    assert dispatcher.sent[1][0].title=="iPhone backup fallback needs attention"


def test_delivered_fallback_alert_does_not_suppress_daily_storage_or_full_alert(tmp_path: Path) -> None:
    store=StateStore(make_store_config(tmp_path)); old=datetime(2026,12,1,12,0,tzinfo=timezone.utc); now=datetime(2026,12,23,12,0,tzinfo=timezone.utc)
    store.save(PersistentState(scheduler=SchedulerState(last_success_at=old,last_full_a_at=old)),expected_revision=None)
    dispatcher=FakeDispatcher(); alerts=AlertService(store,dispatcher,timezone_name="Europe/Brussels")
    assert len(alerts.fallback_warning_alert("slot B needs attention",now))==2
    daily=alerts.daily_alert(75*1024**3,now)
    assert len(daily)==2 and len(dispatcher.sent)==2
    assert "Storage:" in dispatcher.sent[1][0].body and "Full backup:" in dispatcher.sent[1][0].body

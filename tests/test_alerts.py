from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from iphone_backup.alerts import AlertService
from iphone_backup.models import PersistentState, SchedulerState
from iphone_backup.notifications import ChannelResult
from iphone_backup.state_store import StateStore


class FakeDispatcher:
    def __init__(self):
        self.sent = []

    def send(self, notification, *, channels=None):
        self.sent.append((notification, channels))
        selected = channels or {"email", "iphone"}
        return [ChannelResult(name, True) for name in ("email", "iphone") if name in selected]


def deliveries(path: Path) -> dict:
    return json.loads((path / "alert-delivery.json").read_text(encoding="utf-8"))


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
    state = deliveries(tmp_path)
    assert state["schema_version"] == 2
    assert "storage" in state["email"]
    assert "storage" in state["iphone"]


def test_backup_age_alert_has_its_own_daily_throttle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(last_success_at=old, last_full_a_at=old)
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    assert len(alerts.backup_age_alert(now)) == 2
    assert alerts.backup_age_alert(now) == []
    assert len(dispatcher.sent) == 1
    assert "backup_age" in deliveries(tmp_path)["email"]


def test_storage_warning_is_not_suppressed_by_backup_age_warning(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(last_success_at=old, last_full_a_at=old)
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    assert len(alerts.backup_age_alert(now)) == 2
    assert len(alerts.storage_alert(75 * 1024**3, now)) == 2
    assert alerts.storage_alert(70 * 1024**3, now) == []
    assert alerts.backup_age_alert(now) == []
    assert len(dispatcher.sent) == 2


def test_daily_alert_combines_classes_when_both_are_due(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(last_success_at=old, last_full_a_at=old)
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    sent = alerts.daily_alert(75 * 1024**3, now)

    assert len(sent) == 2
    assert len(dispatcher.sent) == 1
    assert "Storage:" in dispatcher.sent[0][0].body
    assert "Backup age:" in dispatcher.sent[0][0].body
    state = deliveries(tmp_path)
    assert "storage" in state["email"] and "backup_age" in state["email"]
    assert alerts.storage_alert(70 * 1024**3, now) == []
    assert alerts.backup_age_alert(now) == []


def test_all_channel_failures_do_not_consume_daily_alert_allowance(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.save(PersistentState(), expected_revision=None)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    class FailedDispatcher:
        def send(self, notification, *, channels=None):
            selected = channels or {"email", "iphone"}
            return [ChannelResult(name, False, "offline") for name in ("email", "iphone") if name in selected]

    failed = AlertService(store, FailedDispatcher(), timezone_name="Europe/Brussels")
    results = failed.storage_alert(75 * 1024**3, now)
    assert results and not any(item.delivered for item in results)
    assert not (tmp_path / "alert-delivery.json").exists()

    dispatcher = FakeDispatcher()
    retry = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    results = retry.storage_alert(75 * 1024**3, now)
    assert len(results) == 2
    assert len(dispatcher.sent) == 1
    assert "storage" in deliveries(tmp_path)["email"]


def test_alert_retries_only_the_channel_that_failed_today(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.save(PersistentState(), expected_revision=None)
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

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
    first = alerts.storage_alert(75 * 1024**3, now)
    second = alerts.storage_alert(75 * 1024**3, now)

    assert [item.channel for item in first] == ["email", "iphone"]
    assert [item.channel for item in second] == ["iphone"]
    assert dispatcher.calls == [{"email", "iphone"}, {"iphone"}]
    state = alerts._channel_deliveries()
    assert "storage" in state["email"]
    assert "storage" not in state["iphone"]


def test_alert_delivery_state_rejects_symlink(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.save(PersistentState(), expected_revision=None)
    outside = tmp_path / "outside.json"
    outside.write_text('{"schema_version": 2, "email": {}, "iphone": {}}')
    delivery_path = tmp_path / "alert-delivery.json"
    delivery_path.symlink_to(outside)
    alerts = AlertService(store, FakeDispatcher(), timezone_name="Europe/Brussels")

    with pytest.raises(RuntimeError, match="single-link regular file"):
        alerts._channel_deliveries()


def test_recent_incremental_success_prevents_stale_full_backup_from_triggering_alert(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(
            last_success_at=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
            last_full_a_at=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            last_full_b_at=datetime(2026, 9, 6, 12, 0, tzinfo=timezone.utc),
        )
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    assert alerts.backup_age_alert(now) == []
    assert dispatcher.sent == []



def test_first_successless_run_starts_age_clock_without_immediate_warning(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.save(PersistentState(), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    assert alerts.backup_age_alert(now) == []
    assert dispatcher.sent == []
    assert (tmp_path / "backup-age-baseline.json").is_file()

    overdue = alerts.backup_age_alert(now + timedelta(days=11))
    assert len(overdue) == 2
    assert len(dispatcher.sent) == 1



def test_quarterly_full_refresh_warning_has_30_day_cooldown(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(
            last_success_at=now - timedelta(days=1),
            last_full_a_at=now - timedelta(days=102),
            last_full_b_at=now - timedelta(days=97),
        )
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    first = alerts.daily_alert(200 * 1024**3, now)
    assert len(first) == 2
    assert len(dispatcher.sent) == 1
    assert "Quarterly full refresh" in dispatcher.sent[0][0].body

    assert alerts.daily_alert(200 * 1024**3, now + timedelta(days=1)) == []
    assert len(dispatcher.sent) == 1

    later = alerts.daily_alert(200 * 1024**3, now + timedelta(days=31))
    assert len(later) == 2
    assert len(dispatcher.sent) == 2


def test_full_refresh_warning_waits_if_daily_storage_warning_was_already_sent(
    tmp_path: Path,
) -> None:
    store = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    store.save(PersistentState(
        scheduler=SchedulerState(
            last_success_at=now - timedelta(days=1),
            last_full_a_at=now - timedelta(days=102),
            last_full_b_at=now - timedelta(days=97),
        )
    ), expected_revision=None)
    dispatcher = FakeDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")

    assert len(alerts.storage_alert(70 * 1024**3, now)) == 2
    assert alerts.daily_alert(200 * 1024**3, now) == []
    assert len(dispatcher.sent) == 1

    assert len(alerts.daily_alert(200 * 1024**3, now + timedelta(days=1))) == 2
    assert len(dispatcher.sent) == 2



def test_full_refresh_baseline_does_not_reset_after_incremental_success(tmp_path: Path) -> None:
    from dataclasses import replace
    from iphone_backup.monitor import assess_full_refresh

    store = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    original_full_baseline = now - timedelta(days=120)
    initial = PersistentState(scheduler=SchedulerState(last_success_at=original_full_baseline))
    store.save(initial, expected_revision=None)
    alerts = AlertService(store, FakeDispatcher(), timezone_name="Europe/Brussels")

    first = alerts._full_refresh_baselines(initial, now)
    assert first == {"A": original_full_baseline, "B": original_full_baseline}

    current = store.load()
    incremental_state = replace(
        current,
        scheduler=replace(current.scheduler, last_success_at=now - timedelta(days=1)),
    )
    store.save(incremental_state, expected_revision=current.revision)
    persisted = alerts._full_refresh_baselines(incremental_state, now + timedelta(days=1))

    assert persisted == first
    assessment = assess_full_refresh(incremental_state, now + timedelta(days=1), persisted)
    assert assessment.overdue_slots == ("A", "B")

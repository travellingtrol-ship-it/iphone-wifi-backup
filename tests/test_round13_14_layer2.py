from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from iphone_backup.alerts import AlertService
from iphone_backup.battery import BatteryState, DeviceBatteryStates, battery_floor_ok, device_batteries_floor_ok
from iphone_backup.models import PersistentState, SchedulerState, Slot
from iphone_backup.monitor import assess_no_verified_backup
from iphone_backup.notifications import ChannelResult, Notification
from iphone_backup.runner import BackupRunner
from iphone_backup.state_store import StateStore
from tests.test_state_store import make_store_config


class RecordingDispatcher:
    def __init__(self):
        self.calls = []

    def send(self, notification, *, channels=None):
        selected = set(channels or {"email", "iphone"})
        self.calls.append(selected)
        return [ChannelResult(channel, True) for channel in ("email", "iphone") if channel in selected]


def test_battery_floor_requires_known_power_or_sufficient_charge():
    assert battery_floor_ok(BatteryState(19, False), floor_percent=20) is False
    assert battery_floor_ok(BatteryState(20, False), floor_percent=20) is True
    assert battery_floor_ok(BatteryState(1, True), floor_percent=20) is True
    assert battery_floor_ok(BatteryState(None, None), floor_percent=20) is True


def test_both_device_battery_floors_are_enforced_independently():
    states = DeviceBatteryStates(
        laptop=BatteryState(80, False),
        phone=BatteryState(19, False),
    )
    assert not device_batteries_floor_ok(
        states, laptop_floor_percent=30, phone_floor_percent=20
    )
    powered_phone = DeviceBatteryStates(
        laptop=BatteryState(30, False),
        phone=BatteryState(5, True),
    )
    assert device_batteries_floor_ok(
        powered_phone, laptop_floor_percent=30, phone_floor_percent=20
    )


def test_scheduler_attempt_fields_round_trip_through_state():
    now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    state = SchedulerState(
        last_success_at=now,
        last_full_a_at=now,
        last_slot=Slot.A,
        attempt_started_at=now - timedelta(hours=2),
        attempt_deadline_warned_at=now - timedelta(hours=1),
        full_prewarned_stages=("6h", "3h"),
        bootstrap_completed_at=now,
        last_attempt_failure_reason="phone battery low",
        attempt_failure_count=3,
        attempt_next_retry_at=now + timedelta(minutes=4),
    )
    assert SchedulerState.from_dict(state.to_dict()) == state


def test_no_verified_backup_assessment_uses_last_success_time():
    now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    assert assess_no_verified_backup(PersistentState(), now).alert_due
    recent = PersistentState(
        scheduler=SchedulerState(last_success_at=now - timedelta(days=9))
    )
    overdue = PersistentState(
        scheduler=SchedulerState(last_success_at=now - timedelta(days=11))
    )
    assert not assess_no_verified_backup(recent, now).alert_due
    assert assess_no_verified_backup(overdue, now).alert_due


def test_alert_quota_is_independent_for_each_alert_type(tmp_path):
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    dispatcher = RecordingDispatcher()
    alerts = AlertService(store, dispatcher, timezone_name="Europe/Brussels")
    now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    notification = Notification("test", "test body", 3)

    assert len(alerts.send_typed_alert("needs_operator", notification, now)) == 2
    assert len(alerts.send_typed_alert("storage", notification, now)) == 2
    assert alerts.send_typed_alert("needs_operator", notification, now) == []
    assert dispatcher.calls == [
        {"email", "iphone"},
        {"email", "iphone"},
    ]


def test_attempt_failure_persists_exponential_retry_backoff(tmp_path):
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    runner = object.__new__(BackupRunner)
    runner.state_store = store
    runner.config = SimpleNamespace(
        retry_backoff_base_seconds=30,
        retry_backoff_max_seconds=300,
        retry_backoff_alert_after=10,
    )
    runner.alerts = SimpleNamespace(send_typed_alert=lambda *args: [])
    before = datetime.now(timezone.utc)

    runner._record_attempt_failure(Slot.A, "battery below floor")
    first = store.load().scheduler
    assert first.attempt_failure_count == 1
    assert first.last_attempt_failure_reason == "battery below floor"
    assert first.attempt_next_retry_at is not None
    assert first.attempt_next_retry_at >= before + timedelta(seconds=30)

    runner._record_attempt_failure(Slot.A, "phone unavailable")
    second = store.load().scheduler
    assert second.attempt_failure_count == 2
    assert second.attempt_next_retry_at is not None
    assert second.attempt_next_retry_at >= first.attempt_next_retry_at + timedelta(seconds=29)


def test_alert_quota_state_rejects_symlink(tmp_path):
    store = StateStore(make_store_config(tmp_path))
    store.save(PersistentState(), expected_revision=None)
    outside = store.config.coordinator_directory / "outside.json"
    outside.write_text('{"schema_version": 1}', encoding="utf-8")
    (store.config.coordinator_directory / "alert-quota.json").symlink_to(outside)
    alerts = AlertService(store, RecordingDispatcher(), timezone_name="Europe/Brussels")
    now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)

    assert alerts.send_typed_alert(
        "needs_operator", Notification("test", "test", 3), now
    ) == []
    assert alerts.dispatcher.calls == []
    assert (store.config.coordinator_directory / "alert-quota.json").is_symlink()
    assert outside.read_text(encoding="utf-8") == '{"schema_version": 1}'

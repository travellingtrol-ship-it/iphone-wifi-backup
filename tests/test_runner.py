import shutil
import json
import os
import hashlib
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from pathlib import Path
from types import SimpleNamespace

import pytest

from iphone_backup.config import BackupConfig, NotificationConfig
from iphone_backup.generation import GenerationMarker, read_marker, write_marker
from iphone_backup.device_discovery import DiscoveredDevice
from iphone_backup.models import DurabilityEvidence, VerificationEvidence, VerificationLevel, Slot, TransactionPhase, TransactionRecord, PersistentState, PendingSettingsAudit, SchedulerState, WriterState
from iphone_backup.runner import BackupRunner, RunnerDependencies
from iphone_backup.transaction import TransactionError


class FakeStorageGuard:
    def __init__(self, mountpoint, filesystem_uuid):
        self.mountpoint = Path(mountpoint)
        self.filesystem_uuid = filesystem_uuid

    def validate(self):
        return "ext4"


class FakeDiscovery:
    def __init__(self, device_udid, timeout_seconds):
        self.device_udid = device_udid
        self.device = DiscoveredDevice(device_udid, "192.0.2.21", "27.2.1")

    def discover(self):
        return self.device


class FakeVerifier:
    def __init__(self, config):
        self.config = config

    def open_backup(self, path, device_udid=None):
        assert device_udid == self.config.device_udid
        return nullcontext(SimpleNamespace(iter_files=lambda: iter(())))

    def verify_candidate(self, path, device_udid=None):
        return self.verify(path, device_udid)

    def verify_candidate_with_hashes(self, path, device_udid=None):
        return self.verify(path, device_udid), {"0" * 40: "a" * 64}

    def verify_persisted_acceptance(self, path, device_udid=None, *, expected_file_count):
        assert device_udid == self.config.device_udid
        assert expected_file_count == 2

    def verify(self, path, device_udid=None):
        assert device_udid == self.config.device_udid
        return VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=2,
            manifest_ok=True,
            payload_audit_ok=True,
            details="test verifier",
        )


class FakeBackupTool:
    calls = []

    def __init__(self, config, **kwargs):
        self.config = config
        self.free_space_probe = kwargs.get("free_space_probe")
        self.on_started = kwargs.get("on_started")
        self.on_stopped = kwargs.get("on_stopped")

    def run(self, destination_parent, *, full, storage_mount):
        self.calls.append((self.config.device_udid, full, Path(destination_parent)))
        if self.on_started:
            self.on_started(987654)
        device_path = Path(destination_parent) / self.config.device_udid
        device_path.mkdir(parents=True, exist_ok=True)
        (device_path / "Manifest.plist").write_bytes(b"manifest")
        (device_path / "Manifest.db").write_bytes(b"manifest-db")
        (device_path / "Info.plist").write_bytes(b"info")
        (device_path / "Status.plist").write_bytes(b"status")
        if self.on_stopped:
            self.on_stopped()


def make_config(tmp_path: Path) -> BackupConfig:
    mount = tmp_path / "external"
    mount.mkdir()
    return BackupConfig(
        device_udid="device-1",
        filesystem_uuid="11111111-2222-4333-8444-555555555555",
        storage_mountpoint=mount,
        backup_root=mount / "iPhone-Backups",
        state_directory=tmp_path / "internal" / "state",
        lock_path=tmp_path / "internal" / "state" / "runner.lock",
        pymobiledevice3=tmp_path / "bin" / "pymobiledevice3",
        secret_tool="/usr/bin/secret-tool",
        keyring_service="iphone-backup",
        timezone_name="Europe/Brussels",
        discovery_timeout_seconds=1,
        backup_timeout_seconds=100,
        space_check_interval_seconds=1,
        graceful_stop_seconds=1,
        terminate_seconds=1,
        kill_reap_seconds=1,
        min_free_bytes=1,
        alert_free_bytes=100 * 1024**3,
        notifications=NotificationConfig(),
    )



def write_completion_receipt(path: Path, device_udid: str) -> None:
    digest = hashlib.sha256((path / "Manifest.db").read_bytes()).hexdigest()
    (path / ".backup-complete.json").write_text(
        json.dumps({
            "schema": 1,
            "writer_exit": 0,
            "backup_udid": device_udid,
            "finished_at": "2026-12-17T00:00:00+00:00",
            "manifest_sha256": digest,
            "payload_hashes": {},
        }),
        encoding="utf-8",
    )


def make_runner(config: BackupConfig) -> BackupRunner:
    runner = BackupRunner(config)
    runner.notifications_configured = True
    runner.alerts.daily_alert = lambda free, now: []
    return runner


def install_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeBackupTool.calls = []
    monkeypatch.setattr("iphone_backup.runner.StorageGuard", FakeStorageGuard)
    monkeypatch.setattr("iphone_backup.runner.BonjourDeviceDiscovery", FakeDiscovery)
    monkeypatch.setattr("iphone_backup.runner.EncryptedBackupVerifier", FakeVerifier)
    monkeypatch.setattr("iphone_backup.runner.PymobiledeviceBackupTool", FakeBackupTool)
    monkeypatch.setattr("iphone_backup.runner.available_bytes", lambda path: 200 * 1024**3)
    monkeypatch.setattr(
        "iphone_backup.runner.shutil.disk_usage",
        lambda path: SimpleNamespace(total=500 * 1024**3, free=200 * 1024**3),
    )
    safe_battery = SimpleNamespace(
        laptop=SimpleNamespace(percent=100, charging=True),
        phone=SimpleNamespace(percent=100, charging=True),
    )
    monkeypatch.setattr("iphone_backup.runner.read_device_batteries", lambda host, udid: safe_battery)
    monkeypatch.setattr("iphone_backup.runner.importlib.metadata.version", lambda name: "test-version")


def test_runner_dependencies_are_injected_without_default_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    original = make_runner(config)
    dependencies = RunnerDependencies(
        storage_guard=original.storage_guard,
        state_store=original.state_store,
        lock=original.lock,
        verifier=original.verifier,
        settings_inventory=original.settings_inventory,
        settings_audit=original.settings_audit,
        discovery=original.discovery,
        adopter=original.adopter,
        dispatcher=original.dispatcher,
        alerts=original.alerts,
        transaction_manager=original.transaction_manager,
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("default collaborator constructor must not run with injected dependencies")

    for name in (
        "StorageGuard", "StateStore", "ExclusiveRunLock", "EncryptedBackupVerifier",
        "PyiosbackupSettingsInventory", "SettingsAudit", "BonjourDeviceDiscovery",
        "LegacyGenerationAdopter", "NotificationDispatcher", "AlertService", "TransactionManager",
    ):
        monkeypatch.setattr("iphone_backup.runner." + name, forbidden)

    injected = BackupRunner(config, dependencies=dependencies)
    assert injected.transaction_manager is original.transaction_manager
    assert injected.verifier is original.verifier
    assert injected.lock is original.lock


@pytest.mark.parametrize(
    ("due_slot", "accepted", "ordinary_slot", "expected_slot", "expected_full"),
    [
        (Slot.A, {Slot.B}, Slot.B, Slot.A, True),
        (Slot.A, set(), Slot.B, Slot.B, False),
        (Slot.B, {Slot.A}, Slot.A, Slot.B, True),
        (Slot.B, set(), Slot.A, Slot.A, False),
    ],
)
def test_full_refresh_redirect_requires_accepted_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    due_slot: Slot, accepted: set[Slot], ordinary_slot: Slot,
    expected_slot: Slot, expected_full: bool,
) -> None:
    from iphone_backup import runner as runner_module
    from iphone_backup.runner import _RunContext
    from iphone_backup.scheduler import BackupPlan

    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    state = PersistentState(scheduler=SchedulerState(
        last_success_at=now - timedelta(days=5),
        pending_slot=None,
    ))
    monkeypatch.setattr(runner, "_accepted_slots", lambda: set(accepted))
    monkeypatch.setattr(
        runner_module, "plan_next_backup",
        lambda *_args, **_kwargs: BackupPlan(
            ordinary_slot, True, False, now - timedelta(hours=1), "ordinary due"
        ),
    )
    monkeypatch.setattr(
        runner_module, "full_refresh_due",
        lambda _state, slot, *_args, **_kwargs: slot is due_slot,
    )
    ctx = _RunContext(now=now, state=state, storage=SimpleNamespace(proceed=True, reason=""))
    assert runner._plan_due_and_gate(ctx) is None
    assert ctx.plan.slot is expected_slot
    assert ctx.plan.full is expected_full


def test_deferred_full_refresh_does_not_promote_other_slots_ordinary_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup import runner as runner_module
    from iphone_backup.runner import _RunContext
    from iphone_backup.scheduler import BackupPlan

    install_fakes(monkeypatch)
    runner = make_runner(make_config(tmp_path))
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(runner, "_accepted_slots", lambda: {Slot.A})
    monkeypatch.setattr(
        runner_module, "plan_next_backup",
        lambda *_args, **_kwargs: BackupPlan(
            Slot.B, True, False, now - timedelta(hours=1), "ordinary B run"
        ),
    )
    monkeypatch.setattr(
        runner_module, "full_refresh_due",
        lambda _state, slot, *_args, **_kwargs: slot is Slot.A,
    )
    ctx = _RunContext(
        now=now,
        state=PersistentState(scheduler=SchedulerState(last_success_at=now - timedelta(days=5))),
        storage=SimpleNamespace(proceed=True, reason=""),
    )
    assert runner._plan_due_and_gate(ctx) is None
    assert ctx.plan.slot is Slot.B
    assert ctx.plan.full is False


def test_initial_full_a_bootstrap_remains_the_only_missing_peer_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup import runner as runner_module
    from iphone_backup.runner import _RunContext
    from iphone_backup.scheduler import BackupPlan

    install_fakes(monkeypatch)
    runner = make_runner(make_config(tmp_path))
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(runner, "_accepted_slots", lambda: set())
    monkeypatch.setattr(
        runner_module, "plan_next_backup",
        lambda *_args, **_kwargs: BackupPlan(Slot.A, True, True, now, "initial Full A"),
    )
    monkeypatch.setattr(runner_module, "full_refresh_due", lambda *_args, **_kwargs: False)
    ctx = _RunContext(now=now, state=PersistentState(), storage=SimpleNamespace(proceed=True, reason=""))
    assert runner._plan_due_and_gate(ctx) is None
    assert ctx.plan.slot is Slot.A
    assert ctx.plan.full is True


def test_malformed_marker_in_one_slot_does_not_hide_intact_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from iphone_backup import runner as runner_module
    from iphone_backup.verification import VerificationError

    runner = make_runner(make_config(tmp_path))
    now = datetime.now(timezone.utc)
    evidence = VerificationEvidence(
        level=VerificationLevel.PAYLOAD_AUDIT,
        verified_at=now,
        file_count=1,
        manifest_ok=True,
        payload_audit_ok=True,
    )
    monkeypatch.setattr(
        runner_module, "resolve_device_backup_path",
        lambda root, slot_root, udid: Path(root) / slot_root.name / udid,
    )
    monkeypatch.setattr(
        runner_module, "read_marker",
        lambda path: SimpleNamespace(
            slot=Slot(path.parent.name[-1]),
            device_udid=runner.config.device_udid,
            verification=evidence,
            durability=object(),
        ),
    )
    class Verifier:
        def verify_persisted_acceptance(self, path, _udid, *, expected_file_count):
            assert expected_file_count == 1
            if Path(path).parent.name == "Backup-A":
                raise VerificationError("malformed receipt in A")

        def verify(self, *_args, **_kwargs):
            raise AssertionError("scheduler planning must not run a fresh payload audit")
    runner.verifier = Verifier()
    with caplog.at_level("WARNING", logger="iphone_backup"):
        assert runner._accepted_slots() == {Slot.B}
    assert "malformed receipt in A" in caplog.text
    assert "continuing to inspect its peer" in caplog.text


def test_full_prewarning_quota_state_error_does_not_abort_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup.battery import BatteryState, DeviceBatteryStates

    runner = make_runner(make_config(tmp_path))
    runner.alerts.send_typed_alert = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("quota state unreadable")
    )
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    assert runner._maybe_send_full_prewarning(
        now + timedelta(hours=1),
        now,
        DeviceBatteryStates(BatteryState(50, False), BatteryState(50, False)),
    ) is False


def test_attempt_deadline_is_checked_before_low_space_postponement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup import runner as runner_module
    from iphone_backup.runner import _RunContext
    from iphone_backup.scheduler import BackupPlan

    runner = make_runner(make_config(tmp_path))
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    old_attempt = now - timedelta(hours=runner.config.attempt_deadline_hours + 1)
    state = PersistentState(scheduler=SchedulerState(
        last_success_at=now - timedelta(days=5),
        attempt_started_at=old_attempt,
    ))
    monkeypatch.setattr(runner, "_accepted_slots", lambda: {Slot.A, Slot.B})
    monkeypatch.setattr(
        runner_module, "plan_next_backup",
        lambda *_args, **_kwargs: BackupPlan(Slot.A, True, False, now - timedelta(hours=1), "due"),
    )
    monkeypatch.setattr(runner_module, "full_refresh_due", lambda *_args, **_kwargs: False)
    notified = []
    runner._notify_attempt_deadline = lambda slot, elapsed, state: notified.append((slot, elapsed)) or True
    runner._record_failure_safely = lambda *_args: None
    ctx = _RunContext(now=now, state=state, storage=SimpleNamespace(proceed=False, reason="low space"))
    assert runner._plan_due_and_gate(ctx) == "postponed-low-space"
    assert notified and notified[0][0] is Slot.A


def test_existing_completion_receipt_is_removed_before_writer_and_replaced_afterward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    start = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    runner.transaction_manager.clock = lambda: start
    assert runner.run_once(start).startswith("backup-complete:A:full")
    assert runner.run_once(start).startswith("backup-complete:B:full")

    original_run = FakeBackupTool.run
    observed = []

    def check_receipt_removed(self, destination_parent, *, full, storage_mount):
        active = Path(destination_parent) / self.config.device_udid
        observed.append(
            not (active / ".backup-complete.json").exists()
            and not (active / ".iphone-backup-generation.json").exists()
        )
        return original_run(self, destination_parent, full=full, storage_mount=storage_mount)

    monkeypatch.setattr(FakeBackupTool, "run", check_receipt_removed)
    runner.transaction_manager.clock = lambda: start + timedelta(days=5)
    third = runner.run_once(start + timedelta(days=5))
    active_a = config.backup_root / "Backup-A" / config.device_udid
    assert third.startswith("backup-complete:A:incremental")
    assert observed == [True]
    assert (active_a / ".backup-complete.json").is_file()
    assert (active_a / ".iphone-backup-generation.json").is_file()


def test_runner_passes_configured_full_interval_to_alert_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    install_fakes(monkeypatch)
    config = replace(make_config(tmp_path), full_interval_months=7)
    runner = make_runner(config)
    assert runner.alerts.full_interval_months == 7


def test_runner_executes_full_a_then_full_b_then_incremental_a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    start = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    runner.transaction_manager.clock = lambda: start
    first = runner.run_once(start)
    runner.transaction_manager.clock = lambda: start
    second = runner.run_once(start)
    active_a = config.backup_root / "Backup-A" / config.device_udid
    active_b = config.backup_root / "Backup-B" / config.device_udid
    non_target_before = {
        item.relative_to(active_b).as_posix(): item.read_bytes()
        for item in active_b.rglob("*") if item.is_file()
    }
    runner.transaction_manager.clock = lambda: start + timedelta(days=5)
    third = runner.run_once(start + timedelta(days=5))

    assert first.startswith("backup-complete:A:full")
    assert second.startswith("backup-complete:B:full")
    assert third.startswith("backup-complete:A:incremental")
    assert [call[1] for call in FakeBackupTool.calls] == [True, True, False]
    assert {
        item.relative_to(active_b).as_posix(): item.read_bytes()
        for item in active_b.rglob("*") if item.is_file()
    } == non_target_before
    assert read_marker(active_a).verification.level is VerificationLevel.PAYLOAD_AUDIT
    assert read_marker(active_b).verification.level is VerificationLevel.PAYLOAD_AUDIT

    state = runner.state_store.load()
    assert state.scheduler.last_slot is Slot.A
    assert state.scheduler.last_full_a_at == start
    assert state.scheduler.last_full_b_at == start
    assert state.scheduler.full_a_anchor_at == start
    assert state.scheduler.bootstrap_completed_at == start
    assert state.scheduler.last_success_at == start + timedelta(days=5)
    assert state.transaction is None

    assert (active_a / ".iphone-backup-generation.json").is_file()
    assert (active_b / ".iphone-backup-generation.json").is_file()
    receipt = json.loads((active_a / ".backup-complete.json").read_text(encoding="utf-8"))
    assert receipt["schema"] == 1
    assert receipt["writer_exit"] == 0
    assert receipt["backup_udid"] == config.device_udid
    assert isinstance(receipt["manifest_sha256"], str)
    assert len(receipt["manifest_sha256"]) == 64



def test_payload_audit_failure_does_not_publish_receipt_or_touch_other_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    first = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    runner.transaction_manager.clock = lambda: first
    assert runner.run_once(first).startswith("backup-complete:A")
    previous = config.backup_root / "Backup-A" / config.device_udid
    before = {
        item.relative_to(previous).as_posix(): item.read_bytes()
        for item in previous.rglob("*") if item.is_file()
    }

    from iphone_backup.verification import VerificationError
    def fail_audit(self, path, device_udid=None):
        raise VerificationError("simulated missing payload")
    monkeypatch.setattr(FakeVerifier, "verify_candidate_with_hashes", fail_audit)

    result = runner.run_once(first + timedelta(days=5))
    assert result == "failed"
    after = {
        item.relative_to(previous).as_posix(): item.read_bytes()
        for item in previous.rglob("*") if item.is_file()
    }
    assert after == before
    target = config.backup_root / "Backup-B" / config.device_udid
    assert target.is_dir()
    assert not (target / ".backup-complete.json").exists()
    assert not (target / ".iphone-backup-generation.json").exists()
    assert runner.state_store.load().scheduler.pending_slot is Slot.B

def test_unknown_laptop_battery_postpones_backup_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    unknown_laptop = SimpleNamespace(percent=None, charging=None)
    charged_phone = SimpleNamespace(percent=100, charging=True)
    monkeypatch.setattr(
        "iphone_backup.runner.read_device_batteries",
        lambda host, udid: SimpleNamespace(laptop=unknown_laptop, phone=charged_phone),
    )
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    assert runner.run_once(now) == "postponed-battery-low"
    assert FakeBackupTool.calls == []
    assert not (config.backup_root / "Backup-A" / config.device_udid).exists()


def test_runner_keeps_slot_pending_when_phone_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.discovery.device = None
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    assert runner.run_once(now) == "device-unavailable"
    state = runner.state_store.load()
    assert state.scheduler.pending_slot is Slot.A
    assert state.transaction is None
    assert FakeBackupTool.calls == []


def test_runner_aborts_in_place_writer_failure_and_leaves_target_wip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    def failing_run(self, destination_parent, *, full, storage_mount):
        # Simulate a writer process that starts and is then reaped after failure.
        if self.on_started:
            self.on_started(987654)
        if self.on_stopped:
            self.on_stopped()
        raise __import__("iphone_backup.backup_tool", fromlist=["BackupToolError"]).BackupToolError(
            "simulated transfer failure"
        )

    monkeypatch.setattr(FakeBackupTool, "run", failing_run)
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert runner.run_once(now) == "failed"
    state = runner.state_store.load()
    assert state.transaction is None
    assert state.scheduler.pending_slot is Slot.A
    target = config.backup_root / "Backup-A" / config.device_udid
    assert target.is_dir()
    assert not (target / ".backup-complete.json").exists()
    assert not (target / ".iphone-backup-generation.json").exists()


def test_storage_preflight_postpones_when_estimated_growth_would_consume_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    monkeypatch.setattr(
        "iphone_backup.runner.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=60 * 1024**3, free=10 * 1024**3),
    )

    result = runner.run_once(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))

    assert result == "postponed-low-space"
    assert FakeBackupTool.calls == []
    assert not (config.backup_root / "Backup-A" / config.device_udid).exists()


def test_runner_refuses_to_start_unattended_backups_without_both_alert_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = BackupRunner(config)
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    assert runner.run_once(now) == "notifications-not-configured"
    assert FakeBackupTool.calls == []


def test_runner_recovers_markerless_preparing_transaction_after_writer_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    transaction_id = str(uuid4())
    candidate = config.backup_root / ".staging" / transaction_id / config.device_udid
    transaction = TransactionRecord(
        transaction_id=transaction_id,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate),
        active_path=str(config.backup_root / "Backup-A" / config.device_udid),
        rollback_path=str(config.backup_root / ".rollback" / transaction_id / config.device_udid),
        rejected_path=str(config.backup_root / ".rejected" / transaction_id / config.device_udid),
        quarantine_path=str(config.backup_root / ".quarantine" / transaction_id / config.device_udid),
        candidate_uuid=str(uuid4()),
        device_udid=config.device_udid,
        full_backup=True,
    )
    runner.state_store.save(PersistentState(transaction=transaction), expected_revision=None)
    candidate.mkdir(parents=True)
    (candidate / "partial-payload").write_bytes(b"partial")
    runner.discovery.device = None

    result = runner.run_once(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))

    assert result == "device-unavailable"
    assert not candidate.exists()
    state = runner.state_store.load()
    assert state.transaction is None
    assert state.scheduler.pending_slot is Slot.A


def test_runner_preserves_markerless_preparing_candidate_if_writer_still_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    monkeypatch.setattr("iphone_backup.runner.os.killpg", lambda pgid, sig: None)
    transaction_id = str(uuid4())
    candidate = config.backup_root / ".staging" / transaction_id / config.device_udid
    transaction = TransactionRecord(
        transaction_id=transaction_id,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate),
        active_path=str(config.backup_root / "Backup-A" / config.device_udid),
        rollback_path=str(config.backup_root / ".rollback" / transaction_id / config.device_udid),
        rejected_path=str(config.backup_root / ".rejected" / transaction_id / config.device_udid),
        quarantine_path=str(config.backup_root / ".quarantine" / transaction_id / config.device_udid),
        candidate_uuid=str(uuid4()),
        device_udid=config.device_udid,
        full_backup=True,
        writer_state=WriterState.RUNNING,
        writer_pgid=12345,
    )
    runner.state_store.save(PersistentState(transaction=transaction), expected_revision=None)
    candidate.mkdir(parents=True)
    (candidate / "partial-payload").write_bytes(b"partial")

    result = runner.run_once(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))

    assert result == "writer-still-running"
    assert (candidate / "partial-payload").read_bytes() == b"partial"
    assert runner.state_store.load().transaction.phase is TransactionPhase.PREPARING



def test_runner_returns_error_for_unsafe_lock_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    runner = BackupRunner(config)
    target = tmp_path / "lock-target"
    target.write_text("")
    config.lock_path.parent.mkdir(parents=True, exist_ok=True)
    config.lock_path.symlink_to(target)

    result = runner.run_once(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc))

    assert result == "error"


def test_runner_records_incomplete_settings_audit_without_blocking_due_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    generation = str(uuid4())
    active = config.backup_root / "Backup-A" / config.device_udid
    active.mkdir(parents=True)
    evidence = VerificationEvidence(
        level=VerificationLevel.PAYLOAD_AUDIT,
        verified_at=now,
        file_count=1,
        manifest_ok=True,
            payload_audit_ok=True,
    )
    write_marker(
        active,
        GenerationMarker(
            generation_uuid=generation,
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test",
            created_at=now,
            full_backup=True,
            parent_uuid=None,
            verification=evidence,
        ),
    )
    pref = "HomeDomain/Library/Preferences/settings.plist"
    attempts = 0

    def inventory(path, udid):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            from iphone_backup.settings_inventory import SettingsInventoryError
            raise SettingsInventoryError("simulated inventory interruption")
        return {pref: "a" * 64}

    runner.settings_inventory.inventory = inventory
    runner.state_store.save(
        PersistentState(
            scheduler=SchedulerState(last_success_at=now, last_slot=Slot.A, bootstrap_completed_at=now),
            pending_settings_audit=PendingSettingsAudit(
                generation_uuid=generation,
                active_path=str(active),
                device_udid=config.device_udid,
                captured_at=now,
            ),
        ),
        expected_revision=None,
    )

    first_result = runner.run_once(now)
    assert first_result == "not-due"
    assert runner.state_store.load().pending_settings_audit is None
    incomplete = runner.settings_audit.record_for_generation(generation)
    assert incomplete is not None
    assert incomplete["status"] == "incomplete"

    result = runner.run_once(now)

    assert result == "not-due"
    assert runner.state_store.load().pending_settings_audit is None
    assert attempts == 1
    records = [json.loads(line) for line in runner.settings_audit.log_path.read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["generation_uuid"] == generation
    assert records[0]["status"] == "incomplete"


def test_runner_refuses_to_initialize_missing_journal_over_existing_backup_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    config.backup_root.mkdir(parents=True)
    legacy = config.backup_root / "Backup-A"
    legacy.mkdir()
    sentinel = legacy / "preserve.bin"
    sentinel.write_bytes(b"existing backup data")

    runner = make_runner(config)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))

    assert result == "needs-operator:state-missing"
    assert sentinel.read_bytes() == b"existing backup data"
    assert not (config.state_directory / "state.json").exists()
    assert not (legacy / config.device_udid).exists()


def test_runner_passes_device_reported_udid_spelling_to_backup_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.discovery = SimpleNamespace(
        discover=lambda: DiscoveredDevice("DEVICE-1", "192.0.2.21", "27.2.1")
    )

    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))

    assert result.startswith("backup-complete:A:full")
    assert FakeBackupTool.calls[0][0] == "DEVICE-1"


def test_runner_transfer_space_probe_revalidates_ssd_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    calls = []

    class CountingGuard(FakeStorageGuard):
        def validate(self):
            calls.append("identity")
            return "ext4"

        def validate_path_on_mount(self, path):
            calls.append(("mount", Path(path)))

    runner.storage_guard = CountingGuard(config.storage_mountpoint, config.filesystem_uuid)
    monkeypatch.setattr("iphone_backup.runner.available_bytes", lambda path: calls.append("space") or 123)

    assert runner._validated_free_space(config.storage_mountpoint) == 123
    assert calls == ["identity", ("mount", config.backup_root), "space"]


def test_transfer_failure_leaves_target_wip_and_preserves_other_accepted_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup.backup_tool import BackupToolError

    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    runner.state_store.save(PersistentState(scheduler=SchedulerState(
        last_success_at=now - timedelta(days=6),
        last_full_a_at=now - timedelta(days=20),
        last_full_b_at=now - timedelta(days=15),
        last_slot=Slot.B,
        bootstrap_completed_at=now - timedelta(days=20),
    )), expected_revision=None)

    active = config.backup_root / "Backup-A" / config.device_udid
    active.mkdir(parents=True)
    (active / "Manifest.plist").write_bytes(b"manifest")
    (active / "Manifest.db").write_bytes(b"database")
    (active / "Info.plist").write_bytes(b"info")
    (active / "Status.plist").write_bytes(b"status")
    (active / "preserve.bin").write_bytes(b"target slot payload before in-place update")
    previous_uuid = str(uuid4())
    fallback = config.backup_root / "Backup-B" / config.device_udid
    fallback.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"fallback-manifest"),
        ("Manifest.db", b"fallback-database"),
        ("Info.plist", b"fallback-info"),
        ("Status.plist", b"fallback-status"),
    ):
        (fallback / name).write_bytes(data)
    write_completion_receipt(fallback, config.device_udid)
    write_marker(
        fallback,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.B,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=now - timedelta(days=15),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=now - timedelta(days=15),
                file_count=2,
                manifest_ok=True,
            payload_audit_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=5,
                completed_at=now - timedelta(days=15),
            ),
        ),
    )
    # The in-place target's acceptance metadata is removed before the writer starts.
    (active / ".backup-complete.json").write_text(
        json.dumps({
            "schema": 1,
            "writer_exit": 0,
            "backup_udid": config.device_udid,
            "finished_at": "2026-12-16T00:00:00+00:00",
            "manifest_sha256": "0" * 64,
            "payload_hashes": {},
        }),
        encoding="utf-8",
    )
    write_marker(
        active,
        GenerationMarker(
            generation_uuid=previous_uuid,
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=now,
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=now,
                file_count=2,
                manifest_ok=True,
            payload_audit_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=5,
                completed_at=now,
            ),
        ),
    )

    def failing_run(self, destination_parent, *, full, storage_mount):
        if self.on_started:
            self.on_started(987654)
        partial = Path(destination_parent) / self.config.device_udid
        partial.mkdir(parents=True, exist_ok=True)
        assert not (partial / ".backup-complete.json").exists()
        (partial / "partial-payload").write_bytes(b"interrupted transfer")
        if self.on_stopped:
            self.on_stopped()
        raise BackupToolError("simulated transfer failure")

    monkeypatch.setattr(FakeBackupTool, "run", failing_run)
    result = runner.run_once(now)

    assert result == "failed"
    assert not (active / ".iphone-backup-generation.json").exists()
    assert not (active / ".backup-complete.json").exists()
    assert (active / "preserve.bin").read_bytes() == b"target slot payload before in-place update"
    assert (fallback / ".iphone-backup-generation.json").is_file()
    assert (fallback / ".backup-complete.json").is_file()
    assert not (config.backup_root / ".staging").exists()
    state = runner.state_store.load()
    assert state.transaction is None
    assert state.scheduler.pending_slot is Slot.A


def test_explicit_initialization_verifies_existing_ab_generations_and_schedules_full_a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    payloads = {}
    for slot in (Slot.A, Slot.B):
        directory_name = config.device_udid.lower() if slot is Slot.A else config.device_udid
        path = config.backup_root / f"Backup-{slot.value}" / directory_name
        path.mkdir(parents=True)
        for name, data in (
            ("Manifest.plist", b"manifest"),
            ("Manifest.db", b"database"),
            ("Info.plist", b"info"),
            ("Status.plist", b"status"),
            ("preserve.bin", f"slot-{slot.value}".encode()),
        ):
            (path / name).write_bytes(data)
        write_completion_receipt(path, config.device_udid)
        if slot is Slot.B:
            receipt_path = path / ".backup-complete.json"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt["finished_at"] = "2026-12-17T00:01:00+00:00"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        payloads[slot] = (path, (path / "preserve.bin").read_bytes())

    result = runner.initialize_state(
        confirm_device_udid=config.device_udid,
        confirm_backup_root=str(config.backup_root),
        confirm_writer_stopped=True,
    )

    assert result == "initialized:next-slot-A-pending"
    state = runner.state_store.load()
    assert state.scheduler.pending_slot is Slot.A
    assert state.scheduler.last_success_at == datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)
    for slot, (path, payload) in payloads.items():
        marker = read_marker(path)
        assert marker.slot is slot
        assert marker.durability is not None
        assert (path / "preserve.bin").read_bytes() == payload


def test_explicit_initialization_equal_receipt_timestamps_preserves_full_a_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    for slot in (Slot.A, Slot.B):
        directory_name = config.device_udid.lower() if slot is Slot.A else config.device_udid
        path = config.backup_root / f"Backup-{slot.value}" / directory_name
        path.mkdir(parents=True)
        for name, data in (
            ("Manifest.plist", b"manifest"),
            ("Manifest.db", b"database"),
            ("Info.plist", b"info"),
            ("Status.plist", b"status"),
            ("preserve.bin", f"slot-{slot.value}".encode()),
        ):
            (path / name).write_bytes(data)
        # Both receipts intentionally retain the same finished_at timestamp.
        write_completion_receipt(path, config.device_udid)

    result = runner.initialize_state(
        confirm_device_udid=config.device_udid,
        confirm_backup_root=str(config.backup_root),
        confirm_writer_stopped=True,
    )

    assert result == "initialized:next-slot-A-pending"
    state = runner.state_store.load()
    assert state.scheduler.last_slot is Slot.B
    assert state.scheduler.pending_slot is Slot.A


def test_explicit_initialization_refuses_unrecognized_transaction_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    stale = config.backup_root / ".rollback" / "interrupted"
    stale.mkdir(parents=True)

    with pytest.raises(TransactionError, match="transaction or unknown entries"):
        runner.initialize_state(
            confirm_device_udid=config.device_udid,
            confirm_backup_root=str(config.backup_root),
            confirm_writer_stopped=True,
        )

    assert not (config.state_directory / "state.json").exists()


def test_incremental_noop_writer_does_not_receive_scheduler_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    last_success = now - timedelta(days=6)
    active = config.backup_root / "Backup-A" / config.device_udid
    active.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"manifest"),
        ("Manifest.db", b"database"),
        ("Info.plist", b"info"),
        ("Status.plist", b"status"),
        ("preserve.bin", b"verified active payload"),
    ):
        (active / name).write_bytes(data)
    write_completion_receipt(active, config.device_udid)
    previous_uuid = str(uuid4())
    write_marker(
        active,
        GenerationMarker(
            generation_uuid=previous_uuid,
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=now - timedelta(days=20),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=now - timedelta(days=20),
                file_count=2,
                manifest_ok=True,
            payload_audit_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=5,
                completed_at=now - timedelta(days=20),
            ),
        ),
    )
    fallback = config.backup_root / "Backup-B" / config.device_udid
    fallback.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"fallback-manifest"),
        ("Manifest.db", b"fallback-database"),
        ("Info.plist", b"fallback-info"),
        ("Status.plist", b"fallback-status"),
    ):
        (fallback / name).write_bytes(data)
    write_completion_receipt(fallback, config.device_udid)
    write_marker(
        fallback,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.B,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=now - timedelta(days=15),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=now - timedelta(days=15),
                file_count=2,
                manifest_ok=True,
                payload_audit_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=5,
                completed_at=now - timedelta(days=15),
            ),
        ),
    )
    runner.state_store.save(
        PersistentState(
            scheduler=SchedulerState(
                last_success_at=last_success,
                last_full_a_at=now - timedelta(days=20),
                last_full_b_at=now - timedelta(days=15),
                last_slot=Slot.B,
                bootstrap_completed_at=now - timedelta(days=20),
            )
        ),
        expected_revision=None,
    )
    def noop_run(self, destination_parent, *, full, storage_mount):
        self.calls.append((self.config.device_udid, full, Path(destination_parent)))
        if self.on_started:
            self.on_started(987654)
        if self.on_stopped:
            self.on_stopped()

    monkeypatch.setattr(FakeBackupTool, "run", noop_run)
    result = runner.run_once(now)

    assert result == "failed"
    assert FakeBackupTool.calls[-1][1] is False
    assert not (active / ".iphone-backup-generation.json").exists()
    assert not (active / ".backup-complete.json").exists()
    assert (active / "preserve.bin").read_bytes() == b"verified active payload"
    assert (fallback / ".iphone-backup-generation.json").is_file()
    state = runner.state_store.load()
    assert state.scheduler.last_success_at == last_success
    assert state.scheduler.pending_slot is Slot.A
    assert state.transaction is None


def test_overdue_full_backup_alert_is_evaluated_when_ssd_identity_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    runner.state_store.save(
        PersistentState(
            scheduler=SchedulerState(
                last_success_at=now - timedelta(days=15),
                last_full_a_at=now - timedelta(days=20),
                last_full_b_at=now - timedelta(days=15),
                last_slot=Slot.B,
            )
        ),
        expected_revision=None,
    )
    alert_calls = []
    runner.alerts.full_backup_age_alert = lambda when: alert_calls.append(when) or []
    from iphone_backup.storage import StorageIdentityError
    class MissingSSD(FakeStorageGuard):
        def validate(self):
            raise StorageIdentityError("simulated SSD disconnect")
    runner.storage_guard = MissingSSD(config.storage_mountpoint, config.filesystem_uuid)

    assert runner.run_once(now) == "postponed-storage"
    assert alert_calls == [now]


def test_marked_preparing_candidate_survives_registration_failure_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.state_store.save(PersistentState(), expected_revision=None)
    original_register = runner.transaction_manager.register_candidate

    def fail_registration(tx):
        raise TransactionError("simulated journal registration failure")

    monkeypatch.setattr(runner.transaction_manager, "register_candidate", fail_registration)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    assert runner.run_once(now).startswith("needs-operator")

    state = runner.state_store.load()
    assert state.transaction is not None
    assert state.transaction.phase is TransactionPhase.PREPARING
    assert state.transaction.writer_state is WriterState.STOPPED
    candidate = Path(state.transaction.candidate_path)
    assert read_marker(candidate).generation_uuid == state.transaction.candidate_uuid

    monkeypatch.setattr(runner.transaction_manager, "register_candidate", original_register)
    result = runner.run_once(now + timedelta(minutes=1))

    assert result == "recovered:committed"
    assert (config.backup_root / "Backup-A" / config.device_udid).is_dir()
    assert runner.state_store.load().transaction is None


def test_unreadable_settings_artifact_is_logged_without_blocking_future_backup_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup.settings_inventory import SettingsInventoryError
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    active = config.backup_root / "Backup-A" / config.device_udid
    active.mkdir(parents=True)
    generation_uuid = str(uuid4())
    write_marker(
        active,
        GenerationMarker(
            generation_uuid=generation_uuid,
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=now,
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=now,
                file_count=2,
                manifest_ok=True,
            payload_audit_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=1,
                completed_at=now,
            ),
        ),
    )
    runner.state_store.save(
        PersistentState(
            pending_settings_audit=PendingSettingsAudit(
                generation_uuid=generation_uuid,
                active_path=str(active),
                device_udid=config.device_udid,
                captured_at=now,
            )
        ),
        expected_revision=None,
    )
    monkeypatch.setattr(
        runner.settings_inventory,
        "inventory",
        lambda *args, **kwargs: (_ for _ in ()).throw(SettingsInventoryError("unreadable preference")),
    )

    assert runner._complete_pending_settings_audit() is True
    assert runner.state_store.load().pending_settings_audit is None
    record = runner.settings_audit.record_for_generation(generation_uuid)
    assert record is not None
    assert record["status"] == "incomplete"
    assert record["error_type"] == "SettingsInventoryError"


def test_recovery_confirms_persisted_process_group_is_gone_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.discovery.discover = lambda: None
    txid = str(uuid4())
    candidate = config.backup_root / ".staging" / txid / config.device_udid
    candidate.mkdir(parents=True)
    (candidate / "partial-payload").write_bytes(b"partial")
    transaction = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate),
        active_path=str(config.backup_root / "Backup-A" / config.device_udid),
        rollback_path=str(config.backup_root / ".rollback" / txid / config.device_udid),
        rejected_path=str(config.backup_root / ".rejected" / txid / config.device_udid),
        quarantine_path=str(config.backup_root / ".quarantine" / txid / config.device_udid),
        candidate_uuid=str(uuid4()),
        device_udid=config.device_udid,
        full_backup=True,
        writer_state=WriterState.RUNNING,
        writer_pgid=12345,
    )
    runner.state_store.save(PersistentState(transaction=transaction), expected_revision=None)
    monkeypatch.setattr(
        "iphone_backup.runner.os.killpg",
        lambda pgid, sig: (_ for _ in ()).throw(ProcessLookupError()),
    )

    assert runner.run_once(datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)) == "device-unavailable"
    assert runner.state_store.load().transaction is None
    assert not candidate.parent.exists()


def test_ambiguous_writer_start_is_preserved_until_operator_confirms_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.discovery.discover = lambda: None
    txid = str(uuid4())
    candidate = config.backup_root / ".staging" / txid / config.device_udid
    candidate.mkdir(parents=True)
    (candidate / "partial-payload").write_bytes(b"partial")
    transaction = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate),
        active_path=str(config.backup_root / "Backup-A" / config.device_udid),
        rollback_path=str(config.backup_root / ".rollback" / txid / config.device_udid),
        rejected_path=str(config.backup_root / ".rejected" / txid / config.device_udid),
        quarantine_path=str(config.backup_root / ".quarantine" / txid / config.device_udid),
        candidate_uuid=str(uuid4()),
        device_udid=config.device_udid,
        full_backup=True,
        writer_state=WriterState.STARTING,
    )
    runner.state_store.save(PersistentState(transaction=transaction), expected_revision=None)

    assert runner.run_once(datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)) == "writer-still-running"
    assert candidate.is_dir()
    assert runner.resolve_transaction(txid, "confirm-writer-stopped") == "writer-stopped-confirmed"
    assert runner.run_once(datetime(2026, 12, 17, 8, 1, tzinfo=timezone.utc)) == "device-unavailable"
    assert runner.state_store.load().transaction is None


def test_recovery_treats_confirmed_boot_change_as_writer_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    transaction_id = str(uuid4())
    transaction = TransactionRecord(
        transaction_id=transaction_id,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(config.backup_root / ".staging" / transaction_id / config.device_udid),
        active_path=str(config.backup_root / "Backup-A" / config.device_udid),
        rollback_path=str(config.backup_root / ".rollback" / transaction_id / config.device_udid),
        rejected_path=str(config.backup_root / ".rejected" / transaction_id / config.device_udid),
        quarantine_path=str(config.backup_root / ".quarantine" / transaction_id / config.device_udid),
        candidate_uuid=str(uuid4()),
        device_udid=config.device_udid,
        full_backup=True,
        writer_state=WriterState.RUNNING,
        writer_pgid=12345,
        writer_boot_id="11111111-2222-4333-8444-555555555555",
    )
    runner.state_store.save(PersistentState(transaction=transaction), expected_revision=None)
    monkeypatch.setattr("iphone_backup.runner.current_boot_id", lambda: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    monkeypatch.setattr(
        "iphone_backup.runner.os.killpg",
        lambda *args: pytest.fail("must not probe a reused process-group ID after reboot"),
    )

    assert runner._writer_exit_confirmed(transaction) is True
    persisted = runner.state_store.load().transaction
    assert persisted is not None
    assert persisted.writer_state is WriterState.STOPPED
    assert persisted.writer_boot_id is None


def test_runner_reuses_legacy_directory_spelling_for_the_next_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    import iphone_backup.adoption as adoption_module
    class FrozenAdoptionDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 20, 12, 0, tzinfo=tz or timezone.utc)
    monkeypatch.setattr(adoption_module, "datetime", FrozenAdoptionDateTime)
    config = make_config(tmp_path)
    runner = make_runner(config)
    legacy_name = config.device_udid.lower()
    legacy_path = config.backup_root / "Backup-A" / legacy_name
    legacy_path.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"legacy-manifest"),
        ("Manifest.db", b"legacy-database"),
        ("Info.plist", b"legacy-info"),
        ("Status.plist", b"legacy-status"),
    ):
        (legacy_path / name).write_bytes(data)
    write_completion_receipt(legacy_path, config.device_udid)

    # Keep a verified non-target generation so replacing the legacy A slot
    # follows the A/B fallback rule while still exercising its legacy spelling.
    fallback = config.backup_root / "Backup-B" / config.device_udid
    fallback.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"fallback-manifest"),
        ("Manifest.db", b"fallback-database"),
        ("Info.plist", b"fallback-info"),
        ("Status.plist", b"fallback-status"),
    ):
        (fallback / name).write_bytes(data)
    write_completion_receipt(fallback, config.device_udid)
    fallback_receipt = json.loads((fallback / ".backup-complete.json").read_text(encoding="utf-8"))
    fallback_receipt["finished_at"] = "2026-12-18T00:00:00+00:00"
    (fallback / ".backup-complete.json").write_text(json.dumps(fallback_receipt), encoding="utf-8")
    write_marker(
        fallback,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.B,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=datetime.now(timezone.utc),
                file_count=2,
                manifest_ok=True,
            payload_audit_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=5,
                completed_at=datetime.now(timezone.utc),
            ),
        ),
    )

    runner.initialize_state(
        confirm_device_udid=config.device_udid,
        confirm_backup_root=str(config.backup_root),
        confirm_writer_stopped=True,
    )
    runner.discovery = FakeDiscovery(
        config.device_udid.upper(), config.discovery_timeout_seconds
    )

    result = runner.run_once(datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc))

    assert result.startswith("backup-complete:A:full")
    assert FakeBackupTool.calls[0][0] == legacy_name
    assert (legacy_path / ".iphone-backup-generation.json").is_file()
    assert not (config.backup_root / "Backup-A" / config.device_udid.upper()).exists()


def test_initialize_archives_and_imports_stopped_legacy_scheduler_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    config.state_directory.mkdir(parents=True)
    legacy = {
        "schema": 1,
        "last_success": "2026-12-10T10:00:00+00:00",
        "last_slot": "A",
        "last_full_A": "2026-12-01T10:00:00+00:00",
        "last_full_B": "2026-12-06T10:00:00+00:00",
    }
    runner.state_store.path.write_text(json.dumps(legacy))

    with pytest.raises(TransactionError, match="archive-legacy-state"):
        runner.initialize_state(
            confirm_device_udid=config.device_udid,
            confirm_backup_root=str(config.backup_root),
            confirm_writer_stopped=True,
        )

    result = runner.initialize_state(
        confirm_device_udid=config.device_udid,
        confirm_backup_root=str(config.backup_root),
        confirm_writer_stopped=True,
        archive_legacy_state=True,
    )

    assert result == "initialized:legacy-state-imported"
    archives = list(config.state_directory.glob("state.json.legacy.*"))
    assert len(archives) == 1
    assert json.loads(archives[0].read_text()) == legacy
    scheduler = runner.state_store.load().scheduler
    assert scheduler.last_success_at == datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    assert scheduler.last_full_a_at == datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    assert scheduler.last_full_b_at == datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
    assert scheduler.pending_slot is Slot.B


def test_low_space_during_transfer_sends_throttled_storage_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    free = 40 * 1024**3
    alerts = []
    monkeypatch.setattr("iphone_backup.runner.available_bytes", lambda path: free)
    runner.alerts.storage_alert = lambda value, timestamp: alerts.append((value, timestamp))

    assert runner._validated_free_space(config.storage_mountpoint, now) == free
    assert alerts == [(free, now)]


def test_completion_receipt_creation_does_not_follow_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    runner = make_runner(config)
    backup_dir = tmp_path / "candidate"
    backup_dir.mkdir()
    target = tmp_path / "protected-target"
    target.write_bytes(b"must remain unchanged")
    symlink_path = backup_dir / ".backup-complete.json.tmp.fixed"
    symlink_path.symlink_to(target)
    monkeypatch.setattr("iphone_backup.runner.uuid4", lambda: SimpleNamespace(hex="fixed"))

    from iphone_backup.backup_tool import BackupToolError
    with pytest.raises(BackupToolError, match="could not write completion receipt"):
        runner._write_completion_marker(
            backup_dir, config.device_udid, datetime.now(timezone.utc), "a" * 64
        )

    assert target.read_bytes() == b"must remain unchanged"
    assert not symlink_path.is_symlink()


def test_candidate_symlink_is_rejected_without_publishing_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    target = tmp_path / "symlink-target"

    def symlink_run(self, destination_parent, *, full, storage_mount):
        target.mkdir()
        (target / "Info.plist").write_bytes(b"new-info")
        (target / "Manifest.db").write_bytes(b"manifest-db")
        (target / "Manifest.plist").write_bytes(b"manifest")
        (target / "Status.plist").write_bytes(b"status")
        device_path = Path(destination_parent) / self.config.device_udid
        # The in-place runner creates an empty target directory before the writer.
        device_path.rmdir()
        device_path.symlink_to(target, target_is_directory=True)
        if self.on_started:
            self.on_started(987654)
        if self.on_stopped:
            self.on_stopped()

    monkeypatch.setattr(FakeBackupTool, "run", symlink_run)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))

    assert result == "failed"
    candidate = config.backup_root / "Backup-A" / config.device_udid
    assert candidate.is_symlink()
    assert target.is_dir()
    assert not (target / ".backup-complete.json").exists()


def test_writer_failure_mid_transfer_leaves_no_completion_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup.backup_tool import BackupToolError

    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)

    def failing_run(self, destination_parent, *, full, storage_mount):
        partial = Path(destination_parent) / self.config.device_udid
        partial.mkdir(parents=True, exist_ok=True)
        (partial / "Info.plist").write_bytes(b"partial-info")
        (partial / "Manifest.db").write_bytes(b"partial-manifest")
        if self.on_started:
            self.on_started(987654)
        raise BackupToolError("simulated mid-transfer failure")

    monkeypatch.setattr(FakeBackupTool, "run", failing_run)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))

    assert result == "failed"
    assert not list(config.backup_root.rglob(".backup-complete.json"))


def test_runner_verify_candidate_failure_does_not_publish_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from iphone_backup.verification import VerificationError
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    def reject_candidate(path, device_udid=None):
        raise VerificationError("candidate rejected")
    monkeypatch.setattr(runner.verifier, "verify_candidate_with_hashes", lambda path, device_udid=None: reject_candidate(path, device_udid))
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result == "failed"
    assert not list(config.backup_root.rglob(".backup-complete.json"))


def test_runner_verifies_candidate_before_writing_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    calls = []
    original_verify = runner.verifier.verify_candidate_with_hashes
    original_write = runner._write_completion_marker
    def verify_candidate_with_hashes(path, device_udid=None):
        calls.append("verify_candidate")
        return original_verify(path, device_udid)
    def write_receipt(*args, **kwargs):
        calls.append("write_receipt")
        return original_write(*args, **kwargs)
    monkeypatch.setattr(runner.verifier, "verify_candidate_with_hashes", verify_candidate_with_hashes)
    monkeypatch.setattr(runner, "_write_completion_marker", write_receipt)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result.startswith("backup-complete:A:full")
    assert calls == ["verify_candidate", "write_receipt"]


def test_runner_receipt_digest_integration_with_stubbed_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import plistlib
    import sqlite3
    from contextlib import contextmanager
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig, VerificationError
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=config.device_udid))
    @contextmanager
    def open_candidate(path, device_udid=None, *, manifest_bytes=None):
        yield SimpleNamespace(iter_files=lambda: iter([object(), object()]))
    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    def stub_audit(backup, backup_directory, *, expected_payload_hashes=None):
        hashes = {"1" * 40: "a" * 64}
        if expected_payload_hashes is not None and expected_payload_hashes != hashes:
            raise VerificationError("payload content changed since the receipt was written")
        return 2, 20, "test payload audit", hashes if expected_payload_hashes is None else None

    monkeypatch.setattr(verifier, "_audit_payload", stub_audit)
    runner.verifier = verifier
    def valid_writer(self, destination_parent, *, full, storage_mount):
        if self.on_started:
            self.on_started(987654)
        device_path = Path(destination_parent) / self.config.device_udid
        device_path.mkdir(parents=True, exist_ok=True)
        (device_path / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True, "Version": "17.0"}))
        (device_path / "Info.plist").write_bytes(plistlib.dumps({"Unique Identifier": self.config.device_udid, "Target Identifier": self.config.device_udid}))
        (device_path / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
        db = sqlite3.connect(device_path / "Manifest.db")
        db.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY)")
        db.execute("INSERT INTO Files (fileID) VALUES ('one')")
        db.commit()
        db.close()
        if self.on_stopped:
            self.on_stopped()
    monkeypatch.setattr(FakeBackupTool, "run", valid_writer)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result.startswith("backup-complete:A:full")
    committed = config.backup_root / "Backup-A" / config.device_udid
    evidence = verifier.verify(committed, config.device_udid)
    assert evidence.manifest_ok is True
    assert evidence.file_count == 2


def test_dangling_candidate_symlink_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    def dangling_run(self, destination_parent, *, full, storage_mount):
        candidate = Path(destination_parent) / self.config.device_udid
        # The in-place runner creates an empty target directory before the writer.
        candidate.rmdir()
        candidate.symlink_to(tmp_path / "does-not-exist", target_is_directory=True)
        if self.on_started:
            self.on_started(987654)
        if self.on_stopped:
            self.on_stopped()
    monkeypatch.setattr(FakeBackupTool, "run", dangling_run)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result == "failed"
    assert (config.backup_root / "Backup-A" / config.device_udid).is_symlink()
    assert not list(config.backup_root.rglob(".backup-complete.json"))


def test_open_candidate_uses_descriptor_loaded_manifest_plist_without_reopening_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise real candidate file reads and SQLite loading with pyiosbackup adapters stubbed."""
    import plistlib
    import sqlite3
    import sys
    import types
    from packaging.version import Version
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig

    # The clean-rebuild CI job intentionally omits production dependencies.
    # Stub only pyiosbackup's adapter classes; filesystem reads and SQLite
    # deserialization in _open_candidate remain real.
    class FakeManifestPlist:
        def __init__(self, data):
            self._plist_data = data

        @property
        def is_encrypted(self):
            return self._plist_data["IsEncrypted"]

        @property
        def product_version(self):
            return Version(self._plist_data["Lockdown"]["ProductVersion"])

        @property
        def keybag(self):
            return self._plist_data["BackupKeyBag"]

        @property
        def manifest_key(self):
            return self._plist_data["ManifestKey"]

    class FakeKeybag:
        def decrypt(self, ciphertext, manifest_key):
            assert manifest_key == b"test-manifest-key"
            return serialized_database

    class FakeBackup:
        def __init__(self, path, manifest_db, manifest_plist, status, info, keybag):
            self.target_identifier = info["Target Identifier"]

    class FakeManifestDbSqlite3:
        pass

    package = types.ModuleType("pyiosbackup")
    package.__path__ = []
    backup_module = types.ModuleType("pyiosbackup.backup")
    backup_module.Backup = FakeBackup
    keybag_module = types.ModuleType("pyiosbackup.keybag")
    keybag_module.Keybag = types.SimpleNamespace(
        from_manifest=lambda parsed_manifest, password: (
            captured.update(manifest=parsed_manifest, password=password) or FakeKeybag()
        )
    )
    manifest_dbs_module = types.ModuleType("pyiosbackup.manifest_dbs")
    manifest_dbs_module.__path__ = []
    sqlite_module = types.ModuleType("pyiosbackup.manifest_dbs.sqlite3")
    sqlite_module.ManifestDbSqlite3 = FakeManifestDbSqlite3
    manifest_plist_module = types.ModuleType("pyiosbackup.manifest_plist")
    manifest_plist_module.ManifestPlist = FakeManifestPlist
    monkeypatch.setitem(sys.modules, "pyiosbackup", package)
    monkeypatch.setitem(sys.modules, "pyiosbackup.backup", backup_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.keybag", keybag_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.manifest_dbs", manifest_dbs_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.manifest_dbs.sqlite3", sqlite_module)
    monkeypatch.setitem(sys.modules, "pyiosbackup.manifest_plist", manifest_plist_module)

    device_udid = "0123456789abcdef0123456789abcdef01234567"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    manifest_data = {
        "IsEncrypted": True,
        "BackupKeyBag": b"test-keybag",
        "ManifestKey": b"test-manifest-key",
        "Lockdown": {"ProductVersion": "17.0"},
    }
    (backup_dir / "Manifest.plist").write_bytes(plistlib.dumps(manifest_data))
    (backup_dir / "Info.plist").write_bytes(
        plistlib.dumps({"Unique Identifier": device_udid, "Target Identifier": device_udid})
    )
    (backup_dir / "Status.plist").write_bytes(
        plistlib.dumps({"SnapshotState": "finished"})
    )
    database = sqlite3.connect(":memory:")
    database.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY)")
    serialized_database = database.serialize()
    database.close()
    (backup_dir / "Manifest.db").write_bytes(serialized_database)

    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=device_udid))
    monkeypatch.setattr(verifier, "_password", lambda: "test-password")
    captured = {}

    with verifier._open_candidate(backup_dir, device_udid) as backup:
        assert backup.target_identifier == device_udid

    assert captured["password"] == "test-password"
    assert isinstance(captured["manifest"], FakeManifestPlist)
    assert captured["manifest"]._plist_data == manifest_data

def test_runner_manifest_digest_eagain_is_reported_as_backup_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import plistlib
    import iphone_backup.runner as runner_module
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)

    def valid_writer(self, destination_parent, *, full, storage_mount):
        if self.on_started:
            self.on_started(987654)
        device_path = Path(destination_parent) / self.config.device_udid
        device_path.mkdir(parents=True, exist_ok=True)
        (device_path / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True, "Version": "17.0"}))
        (device_path / "Info.plist").write_bytes(plistlib.dumps({"Unique Identifier": self.config.device_udid, "Target Identifier": self.config.device_udid}))
        (device_path / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
        (device_path / "Manifest.db").write_bytes(b"manifest")
        if self.on_stopped:
            self.on_stopped()

    monkeypatch.setattr(FakeBackupTool, "run", valid_writer)
    monkeypatch.setattr(runner_module.os, "read", lambda *args: (_ for _ in ()).throw(BlockingIOError()))
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result == "failed"
    assert not list(config.backup_root.rglob(".backup-complete.json"))


def test_runner_rejects_encrypted_manifest_only_evidence_before_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    encrypted_only = VerificationEvidence(
        level=VerificationLevel.ENCRYPTED_MANIFEST,
        verified_at=datetime.now(timezone.utc),
        file_count=2,
        manifest_ok=True,
    )
    monkeypatch.setattr(runner.verifier, "verify_candidate_with_hashes", lambda path, device_udid=None: (encrypted_only, {}))
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result == "failed"
    assert not list(config.backup_root.rglob(".backup-complete.json"))



def test_runner_rejects_missing_post_receipt_file_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    monkeypatch.setattr(
        runner.verifier,
        "verify",
        lambda path, device_udid=None: VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=None,
            manifest_ok=True,
            payload_audit_ok=True,
        ),
    )
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    assert result == "failed"



def test_inherited_receipt_unlink_stays_pinned_during_candidate_symlink_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.runner as runner_module

    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    first = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    runner.transaction_manager.clock = lambda: first
    assert runner.run_once(first).startswith("backup-complete:A")
    runner.transaction_manager.clock = lambda: first + timedelta(days=5)
    assert runner.run_once(first + timedelta(days=5)).startswith("backup-complete:B")

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_receipt = outside / ".backup-complete.json"
    outside_receipt.write_text("outside receipt must survive", encoding="utf-8")
    real_unlink = runner_module.os.unlink
    swapped = {"done": False}

    def swap_then_unlink(path, *args, **kwargs):
        if path == ".backup-complete.json" and kwargs.get("dir_fd") is not None and not swapped["done"]:
            directory_fd = kwargs["dir_fd"]
            candidate_path = Path(os.readlink(f"/proc/self/fd/{directory_fd}"))
            moved = candidate_path.with_name(candidate_path.name + ".moved")
            candidate_path.rename(moved)
            candidate_path.symlink_to(outside, target_is_directory=True)
            swapped["done"] = True
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(runner_module.os, "unlink", swap_then_unlink)
    runner.transaction_manager.clock = lambda: first + timedelta(days=10)
    result = runner.run_once(first + timedelta(days=10))
    assert result == "failed"
    assert swapped["done"] is True
    assert outside_receipt.read_text(encoding="utf-8") == "outside receipt must survive"



def test_runner_manifest_receipt_digest_reads_in_bounded_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.runner as runner_module

    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    real_run = FakeBackupTool.run
    manifest_bytes = b"m" * (3 * 1024 * 1024 + 17)

    def write_large_manifest(self, destination_parent, *, full, storage_mount):
        real_run(self, destination_parent, full=full, storage_mount=storage_mount)
        device_path = Path(destination_parent) / self.config.device_udid
        (device_path / "Manifest.db").write_bytes(manifest_bytes)

    monkeypatch.setattr(FakeBackupTool, "run", write_large_manifest)
    real_read = os.read
    manifest_reads = []

    def observe_reads(fd: int, size: int) -> bytes:
        try:
            descriptor_path = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            descriptor_path = ""
        if descriptor_path.endswith("/Manifest.db"):
            manifest_reads.append(size)
        return real_read(fd, size)

    monkeypatch.setattr(runner_module.os, "read", observe_reads)
    result = runner.run_once(datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))

    assert result.startswith("backup-complete:A:full")
    assert manifest_reads
    assert max(manifest_reads) <= 1024 * 1024
    receipt = json.loads(
        (config.backup_root / "Backup-A" / config.device_udid / ".backup-complete.json").read_text()
    )
    assert receipt["manifest_sha256"] == hashlib.sha256(manifest_bytes).hexdigest()


def test_runner_reverifies_candidate_after_receipt_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from iphone_backup.verification import VerificationError
    install_fakes(monkeypatch); config=make_config(tmp_path); runner=make_runner(config)
    events=[]; candidate_path={"value":None}
    evidence=VerificationEvidence(level=VerificationLevel.PAYLOAD_AUDIT,verified_at=datetime.now(timezone.utc),file_count=2,manifest_ok=True,details="stubbed candidate audit")
    original_write_receipt=runner._write_completion_marker
    original_verify=runner.verifier.verify
    def verify_candidate(path,device_udid=None):
        candidate_path["value"]=Path(path); events.append("pre-receipt-audit"); return evidence
    def write_receipt(*args,**kwargs):
        events.append("receipt-published"); return original_write_receipt(*args,**kwargs)
    def verify_after_receipt(path,device_udid=None):
        if candidate_path["value"]==Path(path):
            assert (Path(path)/".backup-complete.json").is_file()
            events.append("post-receipt-verification-saw-receipt")
            raise VerificationError("post-receipt verification rejected candidate")
        return original_verify(path,device_udid)
    monkeypatch.setattr(runner.verifier,"verify_candidate_with_hashes",lambda path, device_udid=None: (verify_candidate(path, device_udid), {}))
    monkeypatch.setattr(runner,"_write_completion_marker",write_receipt)
    monkeypatch.setattr(runner.verifier,"verify",verify_after_receipt)
    result=runner.run_once(datetime(2026,12,17,10,0,tzinfo=timezone.utc))
    assert result=="failed"
    assert events==["pre-receipt-audit","receipt-published","post-receipt-verification-saw-receipt"]


def test_runner_pending_slot_update_preserves_fallback_warning(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    runner = BackupRunner(config)
    warning = "non-target slot B needs attention: damaged"
    runner.state_store.save(
        PersistentState(last_fallback_warning=warning),
        expected_revision=None,
    )

    runner._update_pending_slot(Slot.B)

    state = runner.state_store.load()
    assert state.scheduler.pending_slot is Slot.B
    assert state.last_fallback_warning == warning

@pytest.mark.parametrize(
    ("due", "retry", "due_at_offset", "expected"),
    [
        (False, None, timedelta(days=1), "not-due"),
        (True, timedelta(hours=1), timedelta(days=-1), "backoff"),
        (True, None, timedelta(days=1), "not-due"),
    ],
)
def test_scheduler_cheap_gates_return_before_persisted_or_full_slot_audits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    due: bool,
    retry: timedelta | None,
    due_at_offset: timedelta,
    expected: str,
) -> None:
    from iphone_backup import runner as runner_module
    from iphone_backup.runner import _RunContext
    from iphone_backup.scheduler import BackupPlan

    runner = make_runner(make_config(tmp_path))
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    state = PersistentState(scheduler=SchedulerState(
        last_success_at=now - timedelta(days=5),
        bootstrap_completed_at=now - timedelta(days=30),
        attempt_next_retry_at=now + retry if retry is not None else None,
    ))
    monkeypatch.setattr(
        runner_module,
        "plan_next_backup",
        lambda *_args, **_kwargs: BackupPlan(
            Slot.A, due, False, now + due_at_offset, "test schedule"
        ),
    )
    monkeypatch.setattr(runner, "_accepted_slots", lambda: (_ for _ in ()).throw(
        AssertionError("early schedule gate must not inspect slot acceptance")
    ))
    ctx = _RunContext(
        now=now,
        state=state,
        storage=SimpleNamespace(proceed=True, reason=""),
    )
    assert runner._plan_due_and_gate(ctx) == expected


def test_scheduler_accepted_slots_use_persisted_evidence_without_full_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup import runner as runner_module

    runner = make_runner(make_config(tmp_path))
    now = datetime.now(timezone.utc)
    evidence = VerificationEvidence(
        level=VerificationLevel.PAYLOAD_AUDIT,
        verified_at=now,
        file_count=2,
        manifest_ok=True,
        payload_audit_ok=True,
    )
    markers = {
        Slot.A: SimpleNamespace(
            slot=Slot.A, device_udid=runner.config.device_udid,
            verification=evidence, durability=object(),
        ),
        Slot.B: SimpleNamespace(
            slot=Slot.B, device_udid=runner.config.device_udid,
            verification=VerificationEvidence(
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=now,
                file_count=2,
                manifest_ok=True,
            ),
            durability=object(),
        ),
    }
    monkeypatch.setattr(
        runner_module, "resolve_device_backup_path",
        lambda root, slot_root, udid: Path(root) / slot_root.name / udid,
    )
    monkeypatch.setattr(
        runner_module, "read_marker",
        lambda path: markers[Slot(Path(path).parent.name[-1])],
    )
    persisted_checks = []
    class PersistedVerifier:
        def verify_persisted_acceptance(self, path, _udid, *, expected_file_count):
            persisted_checks.append((Path(path).parent.name, expected_file_count))
        def verify(self, *_args, **_kwargs):
            raise AssertionError("full verify must be reserved for the write boundary")
    runner.verifier = PersistedVerifier()

    assert runner._accepted_slots() == {Slot.A}
    assert persisted_checks == [("Backup-A", 2)]

def test_attempt_failure_bookkeeping_exception_is_logged_with_traceback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runner = make_runner(make_config(tmp_path))

    def fail(*_args, **_kwargs):
        raise RuntimeError("simulated bookkeeping disk failure")

    runner._record_attempt_failure = fail
    with caplog.at_level("ERROR", logger="iphone_backup"):
        runner._record_failure_safely(Slot.A, "test failure")

    assert "could not persist or deliver attempt-failure bookkeeping" in caplog.text
    assert "RuntimeError: simulated bookkeeping disk failure" in caplog.text

def test_bootstrap_full_a_preserves_existing_target_when_no_verified_peer_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.state_store.save(PersistentState(), expected_revision=None)

    target = config.backup_root / "Backup-A" / config.device_udid
    target.mkdir(parents=True)
    sentinel = target / "only-local-copy.bin"
    sentinel.write_bytes(b"must survive bootstrap refusal")

    result = runner.run_once(datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc))

    assert result == "needs-operator"
    assert sentinel.read_bytes() == b"must survive bootstrap refusal"
    assert FakeBackupTool.calls == []
    state = runner.state_store.load()
    assert state.transaction is None

def test_bootstrap_full_a_reuses_existing_empty_target_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    runner.state_store.save(PersistentState(), expected_revision=None)

    target = config.backup_root / "Backup-A" / config.device_udid
    target.mkdir(parents=True)
    assert list(target.iterdir()) == []

    result = runner.run_once(datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc))

    assert result.startswith("backup-complete:A:full")
    assert (target / ".backup-complete.json").is_file()
    assert runner.state_store.load().transaction is None

@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("unsafe-path", "needs-operator"),
        ("low-space", "postponed-storage"),
        ("storage-operation", "postponed-storage"),
    ],
)
def test_run_once_returns_exact_error_classification_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str, expected: str
) -> None:
    from iphone_backup.backup_tool import LowSpaceError
    from iphone_backup.storage import StorageOperationError, UnsafeBackupPathError

    install_fakes(monkeypatch)
    runner = make_runner(make_config(tmp_path))
    runner.state_store.save(PersistentState(), expected_revision=None)
    exceptions = {
        "unsafe-path": UnsafeBackupPathError("unsafe backup path"),
        "low-space": LowSpaceError("SSD reserve reached"),
        "storage-operation": StorageOperationError("transient storage operation failed"),
    }
    failure = exceptions[error]

    def fail_before_work(_ctx):
        raise failure

    monkeypatch.setattr(runner, "_check_state_and_alerts", fail_before_work)
    assert runner.run_once(datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)) == expected

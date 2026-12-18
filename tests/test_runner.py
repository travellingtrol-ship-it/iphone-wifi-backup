import json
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
from iphone_backup.runner import BackupRunner
from iphone_backup.transaction import TransactionError


class FakeStorageGuard:
    def __init__(self, mountpoint, filesystem_uuid):
        self.mountpoint = Path(mountpoint)
        self.filesystem_uuid = filesystem_uuid

    def validate(self):
        return "ext4"

    def validate_path_on_mount(self, path):
        return None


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

    def verify(self, path, device_udid=None, *, allow_in_progress=False):
        if device_udid is not None:
            assert device_udid == self.config.device_udid
        return VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=2,
            manifest_ok=True,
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



def tree_snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot = {}
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        info = path.stat(follow_symlinks=False)
        relative = str(path.relative_to(root))
        snapshot[relative] = (
            info.st_ino,
            info.st_size,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    return snapshot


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
        initial_full_backup_estimate_bytes=1,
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
    monkeypatch.setattr("iphone_backup.inplace.PymobiledeviceBackupTool", FakeBackupTool)
    monkeypatch.setattr("iphone_backup.inplace.InPlaceBackupUpdater._full_preflight", lambda self, anchor, target, now: True)
    monkeypatch.setattr("iphone_backup.runner.available_bytes", lambda path: 200 * 1024**3)
    monkeypatch.setattr("iphone_backup.runner.importlib.metadata.version", lambda name: "test-version")


def test_runner_executes_full_a_then_full_b_then_incremental_a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    start = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    runner.transaction_manager.clock = lambda: start
    first = runner.run_once(start)
    runner.transaction_manager.clock = lambda: start + timedelta(days=5)
    second = runner.run_once(start + timedelta(days=5))
    protected_b = config.backup_root / "Backup-B" / config.device_udid
    active_a = config.backup_root / "Backup-A" / config.device_udid
    protected_snapshot = tree_snapshot(protected_b)
    active_a_inode = active_a.stat().st_ino
    runner.transaction_manager.clock = lambda: start + timedelta(days=10)
    third = runner.run_once(start + timedelta(days=10))

    assert first.startswith("backup-complete:A:full")
    assert second.startswith("backup-complete:B:full")
    assert third.startswith("backup-complete:A:incremental")
    assert [call[1] for call in FakeBackupTool.calls] == [True, True, False]
    assert not hasattr(runner, "working_copy")
    assert FakeBackupTool.calls[2][2] == config.backup_root / "Backup-A"
    assert active_a.stat().st_ino == active_a_inode
    assert tree_snapshot(protected_b) == protected_snapshot

    state = runner.state_store.load()
    assert state.scheduler.last_slot is Slot.A
    assert state.scheduler.last_full_a_at == start
    assert state.scheduler.last_full_b_at == start + timedelta(days=5)
    assert state.scheduler.last_success_at == start + timedelta(days=10)
    assert state.transaction is None

    active_a = config.backup_root / "Backup-A" / config.device_udid
    active_b = config.backup_root / "Backup-B" / config.device_udid
    assert (active_a / ".iphone-backup-generation.json").is_file()
    assert (active_b / ".iphone-backup-generation.json").is_file()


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


def test_runner_marks_interrupted_in_place_target_unavailable_on_tool_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    def failing_run(self, destination_parent, *, full, storage_mount):
        FakeBackupTool.calls.append((self.config.device_udid, full, Path(destination_parent)))
        # Simulate a partially written in-place target before the writer exits.
        partial = destination_parent / self.config.device_udid
        partial.mkdir(parents=True, exist_ok=True)
        (partial / "partial-payload").write_bytes(b"partial")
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
    assert (config.backup_root / "Backup-A" / config.device_udid).is_dir()
    assert (config.backup_root / "Backup-A" / ".iphone-backup-in-progress.json").is_file()
    assert state.scheduler.last_success_at is None
    assert runner.retry_state.load().attempts == 1
    assert runner.run_once(now + timedelta(minutes=1)) == "retry-backoff"
    assert len(FakeBackupTool.calls) == 1


def test_runner_continues_backup_when_alert_channels_are_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = BackupRunner(config)
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    assert runner.run_once(now).startswith("backup-complete:A:full")
    assert len(FakeBackupTool.calls) == 1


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
        level=VerificationLevel.ENCRYPTED_MANIFEST,
        verified_at=now,
        file_count=1,
        manifest_ok=True,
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
            scheduler=SchedulerState(last_success_at=now, last_slot=Slot.A),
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
    pending = runner.state_store.load().pending_settings_audit
    assert pending is not None
    assert pending.attempts == 1
    assert pending.next_retry_at == now + timedelta(minutes=15)
    assert runner.settings_audit.record_for_generation(generation) is None

    result = runner.run_once(now + timedelta(minutes=16))

    assert result == "not-due"
    assert runner.state_store.load().pending_settings_audit is None
    assert attempts == 2
    record = runner.settings_audit.record_for_generation(generation)
    assert record is not None
    assert record["status"] == "complete"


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
    result = runner.run_once(datetime.now(timezone.utc) + timedelta(days=6))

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

    result = runner.run_once(datetime.now(timezone.utc) + timedelta(days=6))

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
        payloads[slot] = (path, (path / "preserve.bin").read_bytes())

    result = runner.initialize_state(
        confirm_device_udid=config.device_udid,
        confirm_backup_root=str(config.backup_root),
        confirm_writer_stopped=True,
    )

    assert result == "initialized:full-A-pending"
    state = runner.state_store.load()
    assert state.scheduler.pending_slot is Slot.A
    assert state.scheduler.last_slot is Slot.B
    assert state.scheduler.last_success_at is not None
    for slot, (path, payload) in payloads.items():
        marker = read_marker(path)
        assert marker.slot is slot
        assert marker.durability is not None
        assert (path / "preserve.bin").read_bytes() == payload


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
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=5,
                completed_at=now - timedelta(days=20),
            ),
        ),
    )
    anchor = config.backup_root / "Backup-B" / config.device_udid
    anchor.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"manifest"),
        ("Manifest.db", b"database"),
        ("Info.plist", b"info"),
        ("Status.plist", b"status"),
        ("preserve.bin", b"verified protected anchor"),
    ):
        (anchor / name).write_bytes(data)
    write_marker(
        anchor,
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
    assert read_marker(active).generation_uuid == previous_uuid
    assert (active / "preserve.bin").read_bytes() == b"verified active payload"
    state = runner.state_store.load()
    assert state.scheduler.last_success_at == last_success
    assert state.scheduler.pending_slot is Slot.A
    assert state.transaction is None


def test_overdue_backup_alert_is_evaluated_when_ssd_identity_fails(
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
    runner.alerts.backup_age_alert = lambda when: alert_calls.append(when) or []
    from iphone_backup.storage import StorageIdentityError
    class MissingSSD(FakeStorageGuard):
        def validate(self):
            raise StorageIdentityError("simulated SSD disconnect")
    runner.storage_guard = MissingSSD(config.storage_mountpoint, config.filesystem_uuid)

    assert runner.run_once(now) == "failed"
    assert alert_calls == [now]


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
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=now,
                file_count=2,
                manifest_ok=True,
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

    assert runner._complete_pending_settings_audit(now) is False
    pending = runner.state_store.load().pending_settings_audit
    assert pending is not None
    assert pending.generation_uuid == generation_uuid
    assert pending.attempts == 1
    assert pending.next_retry_at == now + timedelta(minutes=15)
    assert runner.settings_audit.record_for_generation(generation_uuid) is None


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

    protected_b = config.backup_root / "Backup-B" / config.device_udid.upper()
    protected_b.mkdir(parents=True)
    for name, data in (
        ("Manifest.plist", b"wifi-manifest"),
        ("Manifest.db", b"wifi-database"),
        ("Info.plist", b"wifi-info"),
        ("Status.plist", b"wifi-status"),
    ):
        (protected_b / name).write_bytes(data)

    runner.initialize_state(
        confirm_device_udid=config.device_udid,
        confirm_backup_root=str(config.backup_root),
        confirm_writer_stopped=True,
    )
    runner.discovery = FakeDiscovery(
        config.device_udid.upper(), config.discovery_timeout_seconds
    )

    result = runner.run_once(datetime.now(timezone.utc) + timedelta(days=6))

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
    from iphone_backup.backup_tool import LowSpaceError

    install_fakes(monkeypatch)
    config = make_config(tmp_path)
    runner = make_runner(config)
    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    free = 40 * 1024**3
    alerts = []
    monkeypatch.setattr("iphone_backup.runner.available_bytes", lambda path: free)
    runner.alerts.storage_alert = lambda value, timestamp: alerts.append((value, timestamp))

    def low_space_run(self, destination_parent, *, full, storage_mount):
        if self.on_started:
            self.on_started(987654)
        self.free_space_probe(storage_mount)
        if self.on_stopped:
            self.on_stopped()
        raise LowSpaceError("simulated low-space stop")

    monkeypatch.setattr(FakeBackupTool, "run", low_space_run)
    assert runner.run_once(now) == "failed"
    assert alerts == [(free, now)]
    assert runner.retry_state.load().attempts == 0



def test_deferred_storage_warning_is_not_dropped_when_writer_exit_is_unconfirmed(
    tmp_path: Path,
) -> None:
    import logging
    from types import SimpleNamespace

    from iphone_backup.runner import BackupRunner

    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    sent = []
    runner = object.__new__(BackupRunner)
    runner._pending_storage_warning = True
    runner._pending_storage_free_bytes = 40 * 1024**3
    runner.config = SimpleNamespace(storage_mountpoint=tmp_path)
    runner.storage_guard = SimpleNamespace(validate=lambda: None)
    runner.alerts = SimpleNamespace(
        storage_alert=lambda free, at: sent.append(("storage", free, at)),
        operational_alert=lambda message, at: sent.append(("operational", message, at)),
    )
    runner.logger = logging.getLogger("test-deferred-low-space-warning")

    runner._flush_pending_storage_warning(now, writer_stopped=False)

    assert sent[0] == ("storage", 40 * 1024**3, now)
    assert sent[1][0] == "operational"
    assert "exit could not be confirmed" in sent[1][1]


def test_deferred_storage_warning_uses_last_reading_if_ssd_disappears(
    tmp_path: Path,
) -> None:
    import logging
    from types import SimpleNamespace

    from iphone_backup.runner import BackupRunner

    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    sent = []
    def unavailable() -> None:
        raise OSError("SSD disappeared")
    runner = object.__new__(BackupRunner)
    runner._pending_storage_warning = True
    runner._pending_storage_free_bytes = 70 * 1024**3
    runner.config = SimpleNamespace(storage_mountpoint=tmp_path)
    runner.storage_guard = SimpleNamespace(validate=unavailable)
    runner.alerts = SimpleNamespace(
        storage_alert=lambda free, at: sent.append((free, at)),
        operational_alert=lambda message, at: None,
    )
    runner.logger = logging.getLogger("test-deferred-low-space-ssd-gone")

    runner._flush_pending_storage_warning(now, writer_stopped=True)

    assert sent == [(70 * 1024**3, now)]



def test_pending_settings_audit_retries_transient_generation_errors_three_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging
    from types import SimpleNamespace

    import iphone_backup.runner as runner_module
    from iphone_backup.generation import GenerationError
    from iphone_backup.models import PendingSettingsAudit, PersistentState
    from iphone_backup.runner import BackupRunner

    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    pending = PendingSettingsAudit(
        generation_uuid=str(uuid4()),
        active_path=str(tmp_path / "Backup-A" / "device"),
        device_udid="device",
        captured_at=now,
    )

    class FakeStateStore:
        def __init__(self):
            self.state = PersistentState(pending_settings_audit=pending)
        def load(self):
            return self.state
        def update(self, updater):
            self.state = updater(self.state)

    class FakeSettingsAudit:
        def __init__(self):
            self.failures = []
        def record_for_generation(self, generation_uuid):
            return None
        def capture_failure(self, **kwargs):
            self.failures.append(kwargs)

    store = FakeStateStore()
    audit = FakeSettingsAudit()
    runner = object.__new__(BackupRunner)
    runner.state_store = store
    runner.settings_audit = audit
    runner.settings_inventory = SimpleNamespace(
        inventory=lambda *args: (_ for _ in ()).throw(GenerationError("temporary manifest read failure"))
    )
    runner.logger = logging.getLogger("test-settings-audit-retry")
    monkeypatch.setattr(
        runner_module,
        "read_marker",
        lambda path: SimpleNamespace(generation_uuid=pending.generation_uuid, device_udid="device"),
    )

    assert not runner._complete_pending_settings_audit(now)
    first = store.state.pending_settings_audit
    assert first.attempts == 1
    assert first.next_retry_at == now + timedelta(minutes=15)
    assert audit.failures == []

    assert not runner._complete_pending_settings_audit(now + timedelta(minutes=14))
    assert store.state.pending_settings_audit.attempts == 1

    second_time = now + timedelta(minutes=15)
    assert not runner._complete_pending_settings_audit(second_time)
    second = store.state.pending_settings_audit
    assert second.attempts == 2
    assert second.next_retry_at == second_time + timedelta(minutes=30)

    third_time = now + timedelta(minutes=45)
    assert runner._complete_pending_settings_audit(third_time)
    assert store.state.pending_settings_audit is None
    assert len(audit.failures) == 1
    assert audit.failures[0]["error_type"] == "GenerationError"

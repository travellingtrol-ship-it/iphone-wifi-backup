from dataclasses import replace
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sys
import types
from uuid import uuid4

import pytest

from iphone_backup.config import BackupConfig, NotificationConfig
from iphone_backup.adoption import LegacyGenerationAdopter
from iphone_backup.device_discovery import DiscoveredDevice
from iphone_backup.generation import GenerationMarker, read_marker, write_marker
from iphone_backup.models import (DurabilityEvidence, PersistentState, SchedulerState, Slot, TransactionPhase, TransactionRecord, VerificationEvidence, VerificationLevel, WriterState)
from iphone_backup.restore import BackupRestorer, RestoreError
from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig, VerificationError
from iphone_backup.state_store import StateStore


class FakeGuard:
    def validate(self):
        return "ext4"


class FakeVerifier:
    def __init__(self):
        self.password_reads = 0
        self.verified = []

    def verify(self, path, device_udid):
        self.verified.append((Path(path), device_udid))
        return VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=2,
            manifest_ok=True,
        )

    def backup_password(self):
        self.password_reads += 1
        return "secret-from-keyring"


class FakeDiscovery:
    def __init__(self, udid):
        self.device = DiscoveredDevice(udid, "192.0.2.22", "27.2.1")

    def discover(self):
        return self.device


def make_config(tmp_path: Path) -> BackupConfig:
    mount = tmp_path / "external"
    mount.mkdir()
    return BackupConfig(
        device_udid="source-device",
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


def create_backup(
    config: BackupConfig, *, durable=True, slot: Slot = Slot.A,
    created_at: datetime | None = None,
    verification_level: VerificationLevel = VerificationLevel.PAYLOAD_AUDIT,
    payload_audit_ok: bool = False,
) -> Path:
    path = (config.slot_a_backup_directory if slot is Slot.A else config.slot_b_backup_directory) / config.device_udid
    path.mkdir(parents=True)
    (path / "Manifest.plist").write_bytes(b"manifest")
    (path / "Manifest.db").write_bytes(f"manifest-db-{slot.value}".encode())
    marker = GenerationMarker(
        generation_uuid=str(uuid4()),
        transaction_id=str(uuid4()),
        slot=slot,
        device_udid=config.device_udid,
        backup_format="mobilebackup2",
        tool_version="test",
        created_at=created_at or datetime.now(timezone.utc),
        full_backup=True,
        parent_uuid=None,
        verification=VerificationEvidence(
            level=verification_level,
            verified_at=datetime.now(timezone.utc),
            file_count=2,
            manifest_ok=True,
            payload_audit_ok=payload_audit_ok,
        ),
        durability=DurabilityEvidence(
            method="fsync+syncfs",
            filesystem_type="ext4",
            regular_files=3,
            completed_at=datetime.now(timezone.utc),
        ) if durable else None,
    )
    write_marker(path, marker)
    return path


def generation_uuid(config: BackupConfig, slot: Slot) -> str:
    return read_marker((config.slot_a_backup_directory if slot is Slot.A else config.slot_b_backup_directory) / config.device_udid).generation_uuid


def install_restore_api(monkeypatch, calls, *, actual_udid="target-device"):
    package = types.ModuleType("pymobiledevice3")
    lockdown_module = types.ModuleType("pymobiledevice3.lockdown")
    services_module = types.ModuleType("pymobiledevice3.services")
    backup_module = types.ModuleType("pymobiledevice3.services.mobilebackup2")

    class Lockdown:
        udid = actual_udid
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    async def create_using_mobdev2(host):
        calls["host"] = host
        return Lockdown()

    class Service:
        def __init__(self, lockdown):
            self.lockdown = lockdown
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def restore(self, **kwargs):
            calls["restore_args"] = kwargs
            snapshot = Path(kwargs["backup_directory"]) / kwargs["source"]
            calls["snapshot_manifest"] = (snapshot / "Manifest.db").read_bytes()
            calls["snapshot_mode"] = snapshot.stat().st_mode & 0o777

    lockdown_module.create_using_mobdev2 = create_using_mobdev2
    backup_module.Mobilebackup2Service = Service
    package.lockdown = lockdown_module
    package.services = services_module
    services_module.mobilebackup2 = backup_module
    monkeypatch.setitem(sys.modules, "pymobiledevice3", package)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", lockdown_module)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services", services_module)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.mobilebackup2", backup_module)



def test_restore_requires_single_backup_confirmation(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    restorer = BackupRestorer(
        config, FakeVerifier(), storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    assert sum(item.get("accepted") is True for item in restorer.list_accepted_backups()) == 1
    with pytest.raises(RestoreError, match="only one accepted backup"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=False,
        )


def test_large_payload_receipt_survives_write_verify_adoption_and_restore_reaudit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    backup = config.slot_a_backup_directory / config.device_udid
    backup.mkdir(parents=True)
    manifest = b"large-map-manifest"
    (backup / "Manifest.db").write_bytes(manifest)

    payload_hashes: dict[str, str] = {}
    for index in range(720):
        file_id = f"{index:040x}"
        payload_dir = backup / file_id[:2]
        payload_dir.mkdir(exist_ok=True)
        payload = payload_dir / file_id
        payload.write_bytes(f"payload-{index}".encode())
        payload_hashes[file_id] = hashlib.sha256(payload.read_bytes()).hexdigest()

    receipt = {
        "schema": 1,
        "writer_exit": 0,
        "backup_udid": config.device_udid,
        "finished_at": "2026-12-25T00:00:00+00:00",
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "payload_hashes": payload_hashes,
    }
    receipt_path = backup / ".backup-complete.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    assert receipt_path.stat().st_size > 65536

    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid=config.device_udid))
    audit_calls = 0

    @contextmanager
    def open_candidate(_path, _device_udid=None, *, manifest_bytes=None):
        yield object()

    def audit(_backup, path, *, expected_payload_hashes=None):
        nonlocal audit_calls
        audit_calls += 1
        actual = {
            item.name: hashlib.sha256(item.read_bytes()).hexdigest()
            for directory in path.iterdir() if directory.is_dir()
            for item in directory.iterdir() if item.is_file()
        }
        total = sum(item.stat().st_size for directory in path.iterdir() if directory.is_dir()
                    for item in directory.iterdir() if item.is_file())
        if expected_payload_hashes is not None and actual != expected_payload_hashes:
            raise VerificationError("payload content changed since the receipt was written")
        return len(actual), total, "large receipt payload audit", None

    monkeypatch.setattr(verifier, "_open_candidate", open_candidate)
    monkeypatch.setattr(verifier, "_audit_payload", audit)

    # Receipt parsing + content verification, then automatic legacy adoption.
    first_evidence = verifier.verify(backup, config.device_udid)
    assert first_evidence.file_count == 720
    adopter = LegacyGenerationAdopter(config.backup_root, FakeGuard(), verifier.verify)
    adopted = adopter.adopt(backup, slot=Slot.A, device_udid=config.device_udid)
    assert adopted.durability is not None
    assert adopted.verification.file_count == 720

    # Restore inventory performs another fresh payload audit before listing it.
    restorer = BackupRestorer(
        config, verifier, storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    accepted = restorer.list_accepted_backups()
    assert any(item.get("slot") == "A" and item.get("accepted") is True for item in accepted)
    assert audit_calls >= 4


def test_restore_lists_latest_and_previous_and_uses_explicit_previous_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    create_backup(config, slot=Slot.A, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    create_backup(config, slot=Slot.B, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    verifier = FakeVerifier()
    calls = {}
    install_restore_api(monkeypatch, calls)
    restorer = BackupRestorer(
        config, verifier, storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    available = restorer.list_accepted_backups()
    by_slot = {item["slot"]: item for item in available}
    assert by_slot["B"]["position"] == "latest accepted"
    assert by_slot["A"]["position"] == "previous accepted"
    assert by_slot["A"]["verification_level"] == VerificationLevel.PAYLOAD_AUDIT.value

    restorer.restore(
        Slot.A,
        expected_generation_uuid=generation_uuid(config, Slot.A),
        target_udid="target-device",
        confirmed_target_udid="target-device",
            confirm_only_backup=True,
    )
    assert calls["snapshot_manifest"] == b"manifest-db-A"


def test_pending_slot_does_not_veto_other_accepted_generation_in_operator_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    create_backup(config, slot=Slot.A, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    create_backup(config, slot=Slot.B, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    store = StateStore(config)
    tx = TransactionRecord(
        transaction_id=str(uuid4()),
        slot=Slot.B,
        phase=TransactionPhase.NEEDS_OPERATOR,
        candidate_path=str(config.backup_root / ".staging" / "tx" / "source-device"),
        active_path=str(config.slot_b_backup_directory / "source-device"),
        rollback_path=str(config.backup_root / ".rollback" / "tx" / "source-device"),
        rejected_path=str(config.backup_root / ".rejected" / "tx" / "source-device"),
        quarantine_path=str(config.backup_root / ".quarantine" / "tx" / "source-device"),
        candidate_uuid=str(uuid4()),
        device_udid="source-device",
        full_backup=True,
        recovery_note="simulated incomplete backup",
        operator_resume_phase=TransactionPhase.PREPARING,
        writer_state=WriterState.STOPPED,
    )
    store.update(lambda state: replace(
        state,
        scheduler=replace(state.scheduler, pending_slot=Slot.B),
        transaction=tx,
    ))
    verifier = FakeVerifier()
    calls = {}
    install_restore_api(monkeypatch, calls)
    restorer = BackupRestorer(
        config, verifier, storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    available = restorer.list_accepted_backups()
    by_slot = {item["slot"]: item for item in available}
    assert by_slot["B"]["accepted"] is True
    assert by_slot["A"]["accepted"] is True

    restorer.restore(
        Slot.B,
        expected_generation_uuid=generation_uuid(config, Slot.B),
        target_udid="target-device",
        confirmed_target_udid="target-device",
        confirm_only_backup=True,
    )
    restorer.restore(
        Slot.A,
        expected_generation_uuid=generation_uuid(config, Slot.A),
        target_udid="target-device",
        confirmed_target_udid="target-device",
        confirm_only_backup=True,
    )
    assert calls["snapshot_manifest"] == b"manifest-db-A"


def test_restore_refuses_encrypted_manifest_only_generation(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config, verification_level=VerificationLevel.ENCRYPTED_MANIFEST)
    restorer = BackupRestorer(
        config, FakeVerifier(), storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    with pytest.raises(RestoreError, match="not offered for restore"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )

def test_restore_uses_keyring_api_and_preserves_backup_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    backup_path = create_backup(config)
    verifier = FakeVerifier()
    calls = {}
    install_restore_api(monkeypatch, calls)
    class MutatingDiscovery(FakeDiscovery):
        def discover(self):
            (backup_path / "Manifest.db").write_bytes(b"changed after snapshot verification")
            return super().discover()

    restorer = BackupRestorer(
        config,
        verifier,
        storage_guard=FakeGuard(),
        discovery_factory=MutatingDiscovery,
    )

    restorer.restore(
        Slot.A,
        expected_generation_uuid=generation_uuid(config, Slot.A),
        target_udid="target-device",
        confirmed_target_udid="target-device",
        confirm_only_backup=True,
    )

    assert len(verifier.verified) == 2
    assert verifier.verified[0][0] == backup_path
    assert verifier.verified[1][0] != backup_path
    assert verifier.verified[0][1] == "source-device"
    assert verifier.password_reads == 1
    assert calls["host"] == "192.0.2.22"
    snapshot_parent = calls["restore_args"]["backup_directory"]
    assert snapshot_parent != config.slot_a_backup_directory
    assert calls["snapshot_manifest"] == b"manifest-db-A"
    assert calls["snapshot_mode"] & 0o222 == 0
    assert not Path(snapshot_parent).exists()
    assert calls["restore_args"]["source"] == "source-device"
    assert calls["restore_args"]["password"] == "secret-from-keyring"
    assert calls["restore_args"]["copy"] is True
    assert calls["restore_args"]["settings"] is True
    assert calls["restore_args"]["reboot"] is True


def test_restore_requires_exact_target_confirmation(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    verifier = FakeVerifier()
    restorer = BackupRestorer(
        config, verifier, storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    with pytest.raises(RestoreError, match="exactly match"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="different-device",
            confirm_only_backup=True,
        )
    assert verifier.password_reads == 0


def test_restore_refuses_generation_without_durability_evidence(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config, durable=False)
    restorer = BackupRestorer(
        config, FakeVerifier(), storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    with pytest.raises(RestoreError, match="not offered for restore"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )


def test_restore_refuses_unavailable_target_device(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    verifier = FakeVerifier()

    class MissingDiscovery:
        def __init__(self, udid):
            pass
        def discover(self):
            return None

    restorer = BackupRestorer(
        config, verifier, storage_guard=FakeGuard(), discovery_factory=MissingDiscovery
    )
    with pytest.raises(RestoreError, match="not currently discoverable"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )
    assert verifier.password_reads == 0


def test_restore_refuses_unexpected_device_on_lockdown_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    calls = {}
    install_restore_api(monkeypatch, calls, actual_udid="unexpected-device")
    restorer = BackupRestorer(
        config,
        FakeVerifier(),
        storage_guard=FakeGuard(),
        discovery_factory=FakeDiscovery,
    )
    with pytest.raises(RestoreError, match="encrypted restore failed"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )
    assert "restore_args" not in calls


def test_restore_rejects_symlinked_slot_root_outside_backup_disk(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    outside = tmp_path / "outside"
    outside.mkdir()
    decoy = outside / config.device_udid
    decoy.mkdir()
    (decoy / "Manifest.db").write_bytes(b"outside")
    (decoy / "Manifest.plist").write_bytes(b"outside")
    write_marker(
        decoy,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid=config.device_udid,
            backup_format="mobilebackup2",
            tool_version="decoy",
            created_at=datetime.now(timezone.utc),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=datetime.now(timezone.utc),
                file_count=2,
                manifest_ok=True,
            ),
            durability=DurabilityEvidence(
                method="fsync+syncfs",
                filesystem_type="ext4",
                regular_files=3,
                completed_at=datetime.now(timezone.utc),
            ),
        ),
    )
    slot_root = config.slot_a_backup_directory
    parked = config.slot_a_backup_directory.with_name("Backup-real")
    slot_root.rename(parked)
    slot_root.symlink_to(outside, target_is_directory=True)
    verifier = FakeVerifier()
    restorer = BackupRestorer(
        config, verifier, storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )

    with pytest.raises(RestoreError, match="not offered for restore"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )

    assert verifier.verified == []
    assert (parked / config.device_udid).exists()


def test_restore_converts_keyring_lookup_failure_to_restore_error(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config)

    class MissingPasswordVerifier(FakeVerifier):
        def backup_password(self):
            raise VerificationError("Secret Service unavailable")

    restorer = BackupRestorer(
        config,
        MissingPasswordVerifier(),
        storage_guard=FakeGuard(),
        discovery_factory=FakeDiscovery,
    )
    with pytest.raises(RestoreError, match="password is unavailable from Secret Service"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )


def test_restore_accepts_case_variation_in_authenticated_udid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    calls = {}
    install_restore_api(monkeypatch, calls, actual_udid="TARGET-DEVICE")
    restorer = BackupRestorer(
        config, FakeVerifier(), storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )

    restorer.restore(
        Slot.A,
        expected_generation_uuid=generation_uuid(config, Slot.A),
        target_udid="target-device",
        confirmed_target_udid="target-device",
            confirm_only_backup=True,
    )

    assert calls["restore_args"]["source"] == config.device_udid



def test_restore_default_discovery_uses_configured_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.restore as restore_module

    config = make_config(tmp_path)
    seen = {}

    class CapturingDiscovery:
        def __init__(self, udid, *, timeout_seconds):
            seen["udid"] = udid
            seen["timeout_seconds"] = timeout_seconds

    monkeypatch.setattr(restore_module, "BonjourDeviceDiscovery", CapturingDiscovery)
    restorer = BackupRestorer(config, FakeVerifier(), storage_guard=FakeGuard())

    restorer.discovery_factory("target-device")

    assert seen == {
        "udid": "target-device",
        "timeout_seconds": config.discovery_timeout_seconds,
    }


def test_restore_reports_nonbusy_lock_errors_without_traceback(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.coordinator_lock_path.parent.mkdir(parents=True)
    config.coordinator_lock_path.mkdir()
    restorer = BackupRestorer(
        config,
        FakeVerifier(),
        storage_guard=FakeGuard(),
        discovery_factory=FakeDiscovery,
    )

    with pytest.raises(RestoreError, match="lock could not be acquired safely"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid="not-used",
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )


def test_restore_accepts_physical_restore_only_when_payload_audit_evidence_is_present(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(
        config,
        verification_level=VerificationLevel.PHYSICAL_RESTORE,
        payload_audit_ok=True,
    )
    restorer = BackupRestorer(
        config, FakeVerifier(), storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    available = restorer.list_accepted_backups()
    assert any(item.get("accepted") is True for item in available)



def test_restore_refuses_stale_generation_uuid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    calls = {}
    install_restore_api(monkeypatch, calls)
    restorer = BackupRestorer(
        config, FakeVerifier(), storage_guard=FakeGuard(), discovery_factory=FakeDiscovery
    )
    with pytest.raises(RestoreError, match="generation is no longer at this slot"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=str(uuid4()),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )


def test_restore_snapshot_requires_manifest_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_config(tmp_path)
    create_backup(config)
    calls = {}
    install_restore_api(monkeypatch, calls)

    class SnapshotManifestFalseVerifier(FakeVerifier):
        def verify(self, path, device_udid):
            evidence = super().verify(path, device_udid)
            if len(self.verified) == 2:
                return VerificationEvidence(
                    level=VerificationLevel.ENCRYPTED_MANIFEST,
                    file_count=2,
                    manifest_ok=False,
                )
            return evidence
    monkeypatch.setattr(
        "iphone_backup.restore.has_payload_audit_evidence", lambda evidence: True
    )

    restorer = BackupRestorer(
        config, SnapshotManifestFalseVerifier(),
        storage_guard=FakeGuard(), discovery_factory=FakeDiscovery,
    )
    with pytest.raises(RestoreError, match="private restore snapshot"):
        restorer.restore(
            Slot.A,
            expected_generation_uuid=generation_uuid(config, Slot.A),
            target_udid="target-device",
            confirmed_target_udid="target-device",
            confirm_only_backup=True,
        )


def test_restore_listing_sorts_accepted_before_rejected_and_validates_under_lock(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    create_backup(config, slot=Slot.A, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    verifier = FakeVerifier()
    restorer = BackupRestorer(config, verifier, storage_guard=FakeGuard())
    lock_state = {"held": False}

    class ObservedLock:
        def acquire(self):
            assert not lock_state["held"]
            lock_state["held"] = True
        def release(self):
            assert lock_state["held"]
            lock_state["held"] = False

    guard_calls = []

    class Guard:
        def validate(self):
            guard_calls.append(("validate", lock_state["held"]))
            return "ext4"
        def validate_path_on_mount(self, _path):
            guard_calls.append(("validate_path_on_mount", lock_state["held"]))

    restorer.lock = ObservedLock()
    restorer.storage_guard = Guard()
    records = restorer.list_accepted_backups()
    assert ("validate", False) in guard_calls
    assert ("validate", True) in guard_calls
    assert records[0]["slot"] == "A" and records[0]["accepted"] is True
    assert records[1]["slot"] == "B" and records[1]["accepted"] is False
    assert lock_state["held"] is False


def test_restore_slot_inspection_does_not_swallow_unexpected_programming_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.restore as restore_module

    config = make_config(tmp_path)
    restorer = BackupRestorer(config, FakeVerifier(), storage_guard=FakeGuard())
    monkeypatch.setattr(
        restore_module, "resolve_device_backup_path",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("unexpected bug")),
    )
    with pytest.raises(RuntimeError, match="unexpected bug"):
        restorer._inspect_restore_slots("ext4")


def test_restore_listing_rejects_fresh_file_count_mismatch(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config, slot=Slot.A, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    verifier = FakeVerifier()
    verifier.verify = lambda _path, _udid: VerificationEvidence(
        level=VerificationLevel.PAYLOAD_AUDIT,
        verified_at=datetime.now(timezone.utc),
        file_count=99,
        manifest_ok=True,
    )
    restorer = BackupRestorer(config, verifier, storage_guard=FakeGuard())
    records = restorer.list_accepted_backups()
    accepted = next(item for item in records if item["slot"] == "A")
    assert accepted["accepted"] is False
    assert "did not match the generation marker" in str(accepted["reason"])

def test_restore_slot_a_oversized_json_integer_does_not_hide_valid_slot_b(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    create_backup(config, slot=Slot.A, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    create_backup(config, slot=Slot.B, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    marker_path = config.slot_a_backup_directory / config.device_udid / ".iphone-backup-generation.json"
    marker_path.write_text(
        '{"schema_version":1,"oversized":' + ("9" * 4301) + '}',
        encoding="utf-8",
    )
    restorer = BackupRestorer(config, FakeVerifier(), storage_guard=FakeGuard())
    records = restorer.list_accepted_backups()
    slot_a = next(item for item in records if item["slot"] == "A")
    slot_b = next(item for item in records if item["slot"] == "B")
    assert slot_a["accepted"] is False
    assert slot_b["accepted"] is True


def test_malformed_slot_a_marker_timestamp_does_not_hide_valid_slot_b(tmp_path: Path) -> None:
    import json
    config=make_config(tmp_path)
    create_backup(config,slot=Slot.A,created_at=datetime(2026,1,1,tzinfo=timezone.utc))
    create_backup(config,slot=Slot.B,created_at=datetime(2026,2,1,tzinfo=timezone.utc))
    marker_path=config.slot_a_backup_directory/config.device_udid/".iphone-backup-generation.json"
    payload=json.loads(marker_path.read_text(encoding="utf-8")); payload["created_at"]="not-a-timestamp"
    marker_path.write_text(json.dumps(payload),encoding="utf-8")
    restorer=BackupRestorer(config,FakeVerifier(),storage_guard=FakeGuard())
    records=restorer.list_accepted_backups()
    slot_a=next(item for item in records if item["slot"]=="A")
    slot_b=next(item for item in records if item["slot"]=="B")
    assert slot_a["accepted"] is False and slot_b["accepted"] is True

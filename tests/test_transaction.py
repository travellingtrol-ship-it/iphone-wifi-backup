from dataclasses import replace
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.durability import fsync_directory
from iphone_backup.errors import classify_error
from iphone_backup.generation import GenerationMarker, read_marker, update_marker, write_marker
from iphone_backup.models import (
    DurabilityEvidence,
    PersistentState,
    RecoveryReason,
    SchedulerState,
    Slot,
    TransactionPhase,
    TransactionRecord,
    VerificationEvidence,
    VerificationLevel,
    WriterState,
)
from iphone_backup.state_store import StateStore
from tests.test_state_store import make_store_config
from iphone_backup.storage import durable_rename
from iphone_backup.transaction import NeedsOperatorError, TransactionError, TransactionManager


class FakeStorageGuard:
    def __init__(self, root: Path):
        self.root = root
        self.mountpoint = root

    def validate(self):
        return "ext4"


def evidence() -> VerificationEvidence:
    now = datetime.now(timezone.utc)
    return VerificationEvidence(
        level=VerificationLevel.PAYLOAD_AUDIT,
        verified_at=now,
        file_count=2,
        manifest_ok=True,
        payload_audit_ok=True,
    )


def make_generation(
    path: Path,
    *,
    generation_uuid: str,
    transaction_id: str,
    slot: Slot = Slot.A,
    full_backup: bool = True,
    payload: bool = True,
    parent_uuid: str | None = None,
) -> None:
    path.mkdir(parents=True)
    if payload:
        (path / "Manifest.db").write_bytes(b"manifest")
        (path / "payload").write_bytes(b"payload")
    write_marker(
        path,
        GenerationMarker(
            generation_uuid=generation_uuid,
            transaction_id=transaction_id,
            slot=slot,
            device_udid="test-device",
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=datetime.now(timezone.utc),
            full_backup=full_backup,
            parent_uuid=parent_uuid,
            verification=evidence(),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=2,
                completed_at=datetime.now(timezone.utc),
            ),
        ),
    )


def snapshot_tree(path: Path):
    """Capture directory entries and file bytes for no-mutation assertions."""
    if not path.exists() and not path.is_symlink():
        return None
    snapshot = {}
    for item in sorted(path.rglob("*")):
        relative = item.relative_to(path).as_posix()
        if item.is_symlink():
            snapshot[relative] = ("symlink", os.readlink(item))
        elif item.is_dir():
            snapshot[relative] = ("directory",)
        elif item.is_file():
            snapshot[relative] = ("file", item.read_bytes())
    return snapshot


def setup_transaction(
    tmp_path: Path, *, with_previous: bool = True, full_backup: bool = True,
    verification_runner=None, register: bool = True,
):
    root = tmp_path / "ssd"
    root.mkdir()
    slot = Slot.A
    txid = str(uuid4())
    candidate_uuid = str(uuid4())
    previous_uuid = str(uuid4()) if with_previous else None
    candidate_path = root / ".staging" / txid
    active_path = root / "A" / "Backup"
    rollback_path = root / ".rollback" / txid
    rejected_path = root / ".rejected" / txid
    quarantine_path = root / ".quarantine" / txid
    if previous_uuid:
        make_generation(
            active_path,
            generation_uuid=previous_uuid,
            transaction_id=str(uuid4()),
            full_backup=True,
        )
        make_generation(
            root / "B" / "Backup" / "test-device",
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.B,
            full_backup=True,
        )
    store = StateStore(make_store_config(tmp_path))
    manager = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=(
            verification_runner
            if verification_runner is not None
            else lambda path, device_udid: read_marker(path).verification
        ),
    )
    if not with_previous:
        manager.bootstrap_in_progress = True
    tx = TransactionRecord(
        transaction_id=txid,
        slot=slot,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate_path),
        active_path=str(active_path),
        rollback_path=str(rollback_path),
        rejected_path=str(rejected_path),
        quarantine_path=str(quarantine_path),
        candidate_uuid=candidate_uuid,
        device_udid="test-device",
        full_backup=full_backup,
        previous_uuid=previous_uuid,
    )
    manager.begin_preparing(tx)
    manager.mark_writer_starting(tx.transaction_id)
    manager.mark_writer_running(tx.transaction_id, 12345)
    manager.mark_writer_stopped(tx.transaction_id)
    candidate_path.parent.mkdir(parents=True)
    make_generation(
        candidate_path,
        generation_uuid=candidate_uuid,
        transaction_id=txid,
        full_backup=full_backup,
        parent_uuid=previous_uuid if not full_backup else None,
    )
    if register:
        manager.register_candidate(tx)
    return manager, store, root, tx


def test_promote_commits_candidate_and_retires_previous(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    non_target_before = (root / "B" / "Backup" / "test-device" / "Manifest.db").read_bytes()
    registered = store.load().transaction
    assert registered is not None
    assert registered.durability is not None
    assert registered.durability.filesystem_type == "ext4"
    assert registered.verification.manifest_ok
    assert manager.promote() == "committed"
    assert (root / "A" / "Backup").is_dir()
    assert not Path(tx.rollback_path).exists()
    assert not Path(tx.quarantine_path).exists()
    assert (root / "B" / "Backup" / "test-device" / "Manifest.db").read_bytes() == non_target_before
    assert store.load().transaction is None
    pending_audit = store.load().pending_settings_audit
    assert pending_audit is not None
    assert pending_audit.generation_uuid == tx.candidate_uuid
    assert pending_audit.active_path == tx.active_path
    scheduler = store.load().scheduler
    assert scheduler.last_success_at is not None
    assert scheduler.last_full_a_at is not None
    assert scheduler.last_slot is Slot.A
    assert scheduler.pending_slot is None



def test_promotion_refuses_unverified_non_target_fallback_before_parking(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    fallback = root / "B" / "Backup" / "test-device"
    fallback_marker = read_marker(fallback)
    update_marker(
        fallback,
        replace(
            fallback_marker,
            verification=VerificationEvidence(
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=datetime.now(timezone.utc),
                file_count=2,
                manifest_ok=True,
            ),
        ),
        expected_generation_uuid=fallback_marker.generation_uuid,
        expected_transaction_id=fallback_marker.transaction_id,
    )
    active_before = read_marker(Path(tx.active_path)).generation_uuid
    assert manager.promote() == "committed"
    assert store.load().transaction is None
    assert read_marker(fallback).verification.level is VerificationLevel.ENCRYPTED_MANIFEST
    assert read_marker(Path(tx.active_path)).generation_uuid != active_before
    assert not Path(tx.rollback_path).exists()

def test_legacy_staged_promotion_uses_predecessor_not_peer_fallback(
    tmp_path: Path,
) -> None:
    manager, _store, root, tx = setup_transaction(tmp_path)
    peer = root / "B" / "Backup" / "test-device"
    calls: list[Path] = []
    original = manager.verification_runner

    def recording_verifier(path: Path, device_udid: str):
        calls.append(Path(path))
        return original(path, device_udid)

    manager.verification_runner = recording_verifier
    assert manager.promote() == "committed"
    assert peer not in calls


def test_first_generation_promotes_without_previous(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path, with_previous=False)
    assert manager.promote() == "committed"
    assert (root / "A" / "Backup").is_dir()
    assert store.load().transaction is None
    assert store.load().scheduler.last_full_a_at is not None


def test_rollback_preserves_previous_and_quarantines_candidate(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    assert manager.rollback() == "rolled_back"
    assert (root / "A" / "Backup").is_dir()
    assert Path(tx.rejected_path).is_dir()
    assert not Path(tx.rollback_path).exists()
    assert store.load().transaction is None
    assert store.load().scheduler.pending_slot is Slot.A



def test_rollback_refuses_previous_generation_below_payload_audit(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    marker = read_marker(Path(tx.active_path))
    update_marker(
        Path(tx.active_path),
        replace(
            marker,
            verification=VerificationEvidence(
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=datetime.now(timezone.utc),
                file_count=2,
                manifest_ok=True,
            ),
        ),
        expected_generation_uuid=marker.generation_uuid,
        expected_transaction_id=marker.transaction_id,
    )
    with pytest.raises(NeedsOperatorError, match="lacks required verification"):
        manager.rollback()
    current = store.load().transaction
    assert current is not None and current.phase is TransactionPhase.NEEDS_OPERATOR
    assert Path(tx.active_path).is_dir()

def test_recovery_after_old_generation_rename_before_phase_write(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    assert manager.recover() == "committed"
    assert (root / "A" / "Backup").is_dir()
    assert store.load().transaction is None


def test_recovery_after_candidate_install_before_phase_write(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.OLD_PARKED)
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    assert manager.recover() == "committed"
    assert store.load().transaction is None


def test_recovery_resumes_partial_quarantine_deletion(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    current = store.load().transaction
    assert current is not None
    committed_at = datetime.now(timezone.utc)
    store.update(lambda state: PersistentState(
        revision=state.revision,
        scheduler=replace(state.scheduler, last_success_at=committed_at, last_full_a_at=committed_at),
        transaction=replace(state.transaction, phase=TransactionPhase.RETIRING),
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
    ))
    Path(tx.quarantine_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.rollback_path), Path(tx.quarantine_path))
    (Path(tx.quarantine_path) / "payload").unlink()
    assert manager.recover() == "committed"
    assert not Path(tx.quarantine_path).exists()
    assert store.load().transaction is None


def test_recovery_handles_crash_after_quarantine_marker_unlink(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    current = store.load().transaction
    assert current is not None
    committed_at = datetime.now(timezone.utc)
    store.update(lambda state: PersistentState(
        revision=state.revision,
        scheduler=replace(state.scheduler, last_success_at=committed_at, last_full_a_at=committed_at),
        transaction=replace(state.transaction, phase=TransactionPhase.RETIRING),
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
    ))
    Path(tx.quarantine_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.rollback_path), Path(tx.quarantine_path))
    q = Path(tx.quarantine_path)
    for child in q.iterdir():
        if child.name != ".iphone-backup-generation.json":
            child.unlink()
    (q / ".iphone-backup-generation.json").unlink()
    fsync_directory(q)
    assert manager.recover() == "committed"
    assert not q.exists()
    assert store.load().transaction is None


def test_committed_candidate_identity_mismatch_preserves_previous(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    current = store.load().transaction
    assert current is not None
    store.update(lambda state: PersistentState(
        revision=state.revision,
        scheduler=state.scheduler,
        transaction=replace(state.transaction, phase=TransactionPhase.COMMITTED),
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
    ))
    marker_path = Path(tx.active_path) / ".iphone-backup-generation.json"
    marker_path.unlink()
    write_marker(
        Path(tx.active_path),
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid="test-device",
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=datetime.now(timezone.utc),
            full_backup=True,
            parent_uuid=None,
            verification=evidence(),
        ),
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()
    assert Path(tx.rollback_path).is_dir()
    assert store.load().transaction is not None
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR


def test_recovery_after_quarantine_rename_before_phase_write(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    current = store.load().transaction
    assert current is not None
    committed_at = datetime.now(timezone.utc)
    store.update(lambda state: PersistentState(
        revision=state.revision,
        scheduler=replace(state.scheduler, last_success_at=committed_at, last_full_a_at=committed_at),
        transaction=replace(state.transaction, phase=TransactionPhase.RETIRE_INTENT),
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
    ))
    Path(tx.quarantine_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.rollback_path), Path(tx.quarantine_path))
    assert manager.recover() == "committed"
    assert not Path(tx.quarantine_path).exists()
    assert store.load().transaction is None


def test_recovery_after_candidate_rejection_rename_before_phase_write(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.CANDIDATE_REJECT_INTENT)
    Path(tx.rejected_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.candidate_path), Path(tx.rejected_path))
    assert manager.recover() == "rolled_back"
    assert Path(tx.rejected_path).is_dir()
    assert Path(tx.active_path).is_dir()
    assert store.load().scheduler.pending_slot is Slot.A


def test_recovery_after_previous_restore_rename_before_phase_write(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.CANDIDATE_REJECT_INTENT)
    Path(tx.rejected_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.candidate_path), Path(tx.rejected_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.PREVIOUS_RESTORE_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    durable_rename(root, Path(tx.rollback_path), Path(tx.active_path))
    assert manager.recover() == "rolled_back"
    assert Path(tx.active_path).is_dir()
    assert Path(tx.rejected_path).is_dir()
    assert store.load().transaction is None


def test_incremental_candidate_requires_matching_parent_and_does_not_advance_full_clock(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path, full_backup=False)
    assert manager.promote() == "committed"
    scheduler = store.load().scheduler
    assert scheduler.last_success_at is not None
    assert scheduler.last_full_a_at is None


def test_incremental_candidate_with_wrong_parent_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    txid = str(uuid4())
    previous_uuid = str(uuid4())
    candidate_uuid = str(uuid4())
    candidate_path = root / ".staging" / txid
    active_path = root / "A" / "Backup"
    make_generation(
        active_path,
        generation_uuid=previous_uuid,
        transaction_id=str(uuid4()),
    )
    store = StateStore(make_store_config(tmp_path))
    manager = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    tx = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate_path),
        active_path=str(active_path),
        rollback_path=str(root / ".rollback" / txid),
        rejected_path=str(root / ".rejected" / txid),
        quarantine_path=str(root / ".quarantine" / txid),
        candidate_uuid=candidate_uuid,
        device_udid="test-device",
        full_backup=False,
        previous_uuid=previous_uuid,
    )
    manager.begin_preparing(tx)
    manager.mark_writer_starting(txid)
    manager.mark_writer_running(txid, 12345)
    manager.mark_writer_stopped(txid)
    candidate_path.parent.mkdir(parents=True)
    make_generation(
        candidate_path,
        generation_uuid=candidate_uuid,
        transaction_id=txid,
        full_backup=False,
        parent_uuid=str(uuid4()),
    )
    with pytest.raises(NeedsOperatorError):
        manager.register_candidate(tx)
    assert store.load().transaction is not None
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR
    assert active_path.is_dir()
    assert candidate_path.is_dir()


def test_fresh_verification_failure_blocks_promotion(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    def candidate_fails(path: Path, device_udid: str):
        marker = read_marker(path)
        if marker.generation_uuid == tx.candidate_uuid:
            return VerificationEvidence()
        return marker.verification
    manager.verification_runner = candidate_fails
    with pytest.raises(NeedsOperatorError, match="fresh PAYLOAD_AUDIT verification failed"):
        manager.promote()
    # Candidate verification occurs before parking, so the active generation
    # never leaves its slot when the staged candidate fails verification.
    assert Path(tx.active_path).is_dir()
    assert not Path(tx.rollback_path).exists()
    assert Path(tx.candidate_path).is_dir()
    assert store.load().transaction is not None
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR


def test_abort_preparing_requires_confirmed_writer_exit_and_cleans_only_candidate(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    store = StateStore(make_store_config(tmp_path))
    manager = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    txid = str(uuid4())
    tx = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(root / ".staging" / txid / "device-1"),
        active_path=str(root / "A" / "Backup" / "device-1"),
        rollback_path=str(root / ".rollback" / txid / "device-1"),
        rejected_path=str(root / ".rejected" / txid / "device-1"),
        quarantine_path=str(root / ".quarantine" / txid / "device-1"),
        candidate_uuid=str(uuid4()),
        device_udid="device-1",
        full_backup=True,
    )
    manager.begin_preparing(tx)
    candidate = Path(tx.candidate_path)
    candidate.mkdir(parents=True)
    (candidate / "partial").write_bytes(b"unfinished")
    with pytest.raises(TransactionError, match="confirmed writer exit"):
        manager.abort_preparing(writer_stopped=False)
    assert candidate.is_dir()
    assert manager.abort_preparing(writer_stopped=True) == "aborted"
    assert not candidate.exists()
    assert not candidate.parent.exists()
    assert store.load().transaction is None
    assert store.load().scheduler.pending_slot is Slot.A


def test_recovery_registers_marked_in_place_target_before_registration(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    store = StateStore(make_store_config(tmp_path))
    manager = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    txid = str(uuid4())
    candidate_uuid = str(uuid4())
    candidate = root / "A" / "Backup" / "test-device"
    tx = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate),
        active_path=str(candidate),
        rollback_path=str(root / ".rollback" / txid / "test-device"),
        rejected_path=str(root / ".rejected" / txid / "test-device"),
        quarantine_path=str(root / ".quarantine" / txid / "test-device"),
        candidate_uuid=candidate_uuid,
        device_udid="test-device",
        full_backup=True,
    )
    manager.begin_preparing(tx)
    manager.mark_writer_starting(txid)
    manager.mark_writer_running(txid, 12345)
    manager.mark_writer_stopped(txid)
    make_generation(
        candidate,
        generation_uuid=candidate_uuid,
        transaction_id=txid,
        slot=Slot.A,
        full_backup=True,
    )
    assert manager.recover() == "committed"
    assert candidate.is_dir()
    assert not (root / ".staging").exists()
    assert store.load().transaction is None


@pytest.mark.parametrize("phase", [TransactionPhase.CANDIDATE_READY, TransactionPhase.SWAP_INTENT])
def test_first_full_a_bootstrap_recovers_after_registration_in_each_precommit_phase(
    tmp_path: Path, phase: TransactionPhase
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path, with_previous=False)
    current = store.load().transaction
    assert current is not None and current.phase is TransactionPhase.CANDIDATE_READY
    if phase is TransactionPhase.SWAP_INTENT:
        manager._phase(current, TransactionPhase.SWAP_INTENT)

    # Simulate a fresh process: the in-memory bootstrap flag is not persisted.
    restarted = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    assert restarted.bootstrap_in_progress is False
    assert restarted.recover() == "committed"
    assert restarted.bootstrap_in_progress is True
    assert Path(tx.active_path).is_dir()
    assert store.load().transaction is None
    assert store.load().scheduler.last_full_a_at is not None
    assert not (root / "B" / "Backup").exists()


def test_installed_verified_in_place_candidate_can_be_abandoned_as_wip_without_touching_peer(
    tmp_path: Path,
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    peer = root / "B" / "Backup" / "test-device"
    peer_before = snapshot_tree(peer)
    # Model the in-place writer's completed target: replace the old A contents
    # with the registered candidate, while retaining the independent B peer.
    Path(tx.active_path).rename(tmp_path / "old-target")
    Path(tx.candidate_path).rename(tx.active_path)
    current = store.load().transaction
    assert current is not None
    in_place = replace(
        current,
        candidate_path=tx.active_path,
        phase=TransactionPhase.INSTALLED_VERIFIED,
        previous_uuid=None,
        writer_state=WriterState.STOPPED,
    )
    manager._persist(in_place)
    target = Path(tx.active_path)
    (target / ".backup-complete.json").write_text("receipt")
    payload_before = (target / "payload").read_bytes()

    def fail_candidate(_path: Path, _device_udid: str):
        raise TransactionError("candidate manifest cannot be read")

    manager.verification_runner = fail_candidate
    with pytest.raises(NeedsOperatorError, match="in-place target remains work in progress"):
        manager.recover()
    needs_operator = store.load().transaction
    assert needs_operator is not None
    assert needs_operator.phase is TransactionPhase.NEEDS_OPERATOR
    assert needs_operator.operator_resume_phase is TransactionPhase.INSTALLED_VERIFIED
    assert needs_operator.recovery_reason is RecoveryReason.IN_PLACE_VERIFICATION_FAILED

    assert manager.resolve_operator_state(tx.transaction_id, "abandon-in-place-wip") == "in-place-wip-abandoned"
    assert target.is_dir()
    assert (target / "payload").read_bytes() == payload_before
    assert not (target / ".iphone-backup-generation.json").exists()
    assert not (target / ".backup-complete.json").exists()
    assert snapshot_tree(peer) == peer_before
    assert store.load().transaction is None
    assert store.load().scheduler.pending_slot is Slot.A


def test_operator_state_persistence_failure_is_reported_and_preserves_operator_error(tmp_path: Path) -> None:
    from iphone_backup.state_store import StateStoreError

    manager, store, _, tx = setup_transaction(tmp_path)

    def fail_update(*args, **kwargs):
        raise StateStoreError("simulated state disk failure")

    store.update = fail_update  # type: ignore[method-assign]
    with pytest.raises(NeedsOperatorError, match="could not persist NEEDS_OPERATOR state"):
        manager._operator(tx, "candidate identity is ambiguous")


def test_recovery_aborts_unmarked_candidate_when_writer_never_started(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    store = StateStore(make_store_config(tmp_path))
    manager = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    txid = str(uuid4())
    candidate = root / ".staging" / txid
    tx = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate),
        active_path=str(root / "A" / "Backup"),
        rollback_path=str(root / ".rollback" / txid),
        rejected_path=str(root / ".rejected" / txid),
        quarantine_path=str(root / ".quarantine" / txid),
        candidate_uuid=str(uuid4()),
        device_udid="test-device",
        full_backup=True,
    )
    manager.begin_preparing(tx)
    candidate.mkdir(parents=True)
    (candidate / "partial").write_bytes(b"unfinished")
    assert manager.recover() == "aborted"
    assert not candidate.exists()
    assert store.load().transaction is None


def test_retirement_refuses_symlink_inside_quarantine_and_preserves_outside_data(
    tmp_path: Path,
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    quarantine = root / ".quarantine" / "manual-test"
    generation_uuid = str(uuid4())
    transaction_id = str(uuid4())
    make_generation(
        quarantine,
        generation_uuid=generation_uuid,
        transaction_id=transaction_id,
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("preserve")
    (quarantine / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(NeedsOperatorError, match="symlink in protected tree"):
        manager._delete_generation_tree(quarantine, generation_uuid, Slot.A)

    assert (outside / "keep").read_text() == "preserve"
    assert quarantine.is_dir()
    assert store.load().transaction is not None


def test_recovery_rechecks_ambiguous_paths_after_operator_state_write_failure(
    tmp_path: Path,
) -> None:
    from iphone_backup.state_store import StateStoreError

    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)

    # Three simultaneous generation locations are ambiguous and must never
    # be promoted or retired. Simulate a transient failure to persist the halt.
    Path(tx.rollback_path).parent.mkdir(parents=True)
    make_generation(
        Path(tx.rollback_path),
        generation_uuid=str(uuid4()),
        transaction_id=str(uuid4()),
    )
    original_update = store.update
    calls = 0

    def fail_once(transform):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise StateStoreError("simulated transient state-store failure")
        return original_update(transform)

    store.update = fail_once  # type: ignore[method-assign]
    with pytest.raises(NeedsOperatorError, match="could not persist NEEDS_OPERATOR"):
        manager.recover()

    # The durable phase remains SWAP_INTENT, but all conflicting paths remain.
    assert store.load().transaction.phase is TransactionPhase.SWAP_INTENT
    assert Path(tx.active_path).is_dir()
    assert Path(tx.candidate_path).is_dir()
    assert Path(tx.rollback_path).is_dir()

    # On restart/retry the same filesystem ambiguity is re-detected and
    # durably latched before any rename or promotion can occur.
    with pytest.raises(NeedsOperatorError, match="ambiguous paths at SWAP_INTENT"):
        manager.recover()
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR
    assert Path(tx.active_path).is_dir()
    assert Path(tx.candidate_path).is_dir()
    assert Path(tx.rollback_path).is_dir()


def test_retirement_preflights_bind_mounts_before_deleting_any_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.durability as durability_module
    import iphone_backup.storage as storage_module
    import iphone_backup.transaction as transaction_module

    manager, store, root, tx = setup_transaction(tmp_path)
    quarantine = Path(tx.quarantine_path)
    quarantine.parent.mkdir(parents=True)
    retired_uuid = str(uuid4())
    make_generation(
        quarantine,
        generation_uuid=retired_uuid,
        transaction_id=str(uuid4()),
    )
    early_file = quarantine / "a-first-file"
    early_file.write_text("must remain untouched")
    nested = quarantine / "z-nested-bind-mount"
    nested.mkdir()
    (nested / "outside-data").write_text("preserve")

    def mount_id(fd: int) -> int:
        target = os.readlink(f"/proc/self/fd/{fd}")
        return 2 if target.endswith("/z-nested-bind-mount") else 1

    monkeypatch.setattr(durability_module, "mount_id_for_fd", mount_id)
    monkeypatch.setattr(storage_module, "mount_id_for_fd", mount_id)
    monkeypatch.setattr(transaction_module, "mount_id_for_fd", mount_id)

    with pytest.raises(NeedsOperatorError, match="mount preflight"):
        manager._delete_generation_tree(quarantine, retired_uuid, Slot.A)

    assert early_file.read_text() == "must remain untouched"
    assert (nested / "outside-data").read_text() == "preserve"


def test_commit_survives_backward_wall_clock_adjustment(tmp_path: Path) -> None:
    manager, store, _root, _tx = setup_transaction(tmp_path)
    future = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    observed = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    store.update(lambda state: PersistentState(
        revision=state.revision,
        scheduler=replace(
            state.scheduler,
            last_success_at=future,
            last_full_b_at=future,
        ),
        transaction=state.transaction,
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
        pending_settings_audit=state.pending_settings_audit,
    ))
    manager.clock = lambda: observed

    assert manager.promote() == "committed"
    scheduler = store.load().scheduler
    assert scheduler.last_success_at == future
    assert scheduler.last_full_b_at == future
    assert scheduler.last_full_a_at == observed


def test_recovery_does_not_advance_after_visible_rename_until_parent_barriers_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))

    def fail_recovery_barrier(*paths: str) -> None:
        raise TransactionError("simulated recovered-rename fsync failure")

    monkeypatch.setattr(manager, "_sync_visible_rename", fail_recovery_barrier)
    with pytest.raises(TransactionError, match="recovered-rename fsync failure"):
        manager.recover()

    persisted = store.load().transaction
    assert persisted is not None
    assert persisted.phase is TransactionPhase.SWAP_INTENT
    assert Path(tx.rollback_path).is_dir()
    assert not Path(tx.active_path).exists()


def test_abort_preparing_removes_only_its_transaction_private_staging_tree(
    tmp_path: Path,
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    sibling = root / ".staging" / "another-transaction"
    sibling.mkdir(parents=True)
    (sibling / "keep").write_text("preserve")
    store.update(lambda state: PersistentState(
        revision=state.revision,
        scheduler=state.scheduler,
        transaction=replace(state.transaction, phase=TransactionPhase.PREPARING),
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
        pending_settings_audit=state.pending_settings_audit,
    ))
    (Path(tx.candidate_path) / ".iphone-backup-generation.json").unlink()

    assert manager.abort_preparing(writer_stopped=True) == "aborted"
    assert not Path(tx.candidate_path).exists()
    assert (sibling / "keep").read_text() == "preserve"


def test_begin_preparing_rejects_candidate_outside_private_staging_layout(
    tmp_path: Path,
) -> None:
    manager, _store, root, tx = setup_transaction(tmp_path)
    malicious = replace(tx, candidate_path=str(root / "A" / "Backup" / "other-device"))

    with pytest.raises(TransactionError, match="transaction-private"):
        manager._staging_root(malicious)


def test_unverifiable_installed_candidate_rolls_back_only_after_previous_reverifies(
    tmp_path: Path,
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    previous_uuid = tx.previous_uuid
    assert previous_uuid is not None

    def verifier(path: Path, device_udid: str):
        if Path(path) == Path(tx.active_path):
            raise RuntimeError("candidate manifest is unreadable")
        return read_marker(path).verification

    manager.verification_runner = verifier

    assert manager.promote() == "rolled_back"
    assert read_marker(Path(tx.active_path)).generation_uuid == previous_uuid
    assert read_marker(Path(tx.rejected_path)).generation_uuid == tx.candidate_uuid
    assert not Path(tx.rollback_path).exists()
    assert store.load().transaction is None
    assert store.load().scheduler.last_success_at is None


def test_postcommit_verification_failure_persists_needs_operator_and_preserves_previous(
    tmp_path: Path,
) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    previous_uuid = tx.previous_uuid
    assert previous_uuid is not None
    active_checks = 0

    def verifier(path: Path, device_udid: str):
        nonlocal active_checks
        if Path(path) == Path(tx.active_path):
            active_checks += 1
            if active_checks >= 2:
                raise RuntimeError("committed manifest became unreadable")
        return read_marker(path).verification

    manager.verification_runner = verifier
    with pytest.raises(NeedsOperatorError, match="committed active generation"):
        manager.promote()

    state = store.load()
    assert state.transaction is not None
    assert state.transaction.phase is TransactionPhase.NEEDS_OPERATOR
    assert state.scheduler.last_success_at is not None
    assert read_marker(Path(tx.rollback_path)).generation_uuid == previous_uuid
    assert read_marker(Path(tx.active_path)).generation_uuid == tx.candidate_uuid


def test_invalid_staged_candidate_is_rejected_before_previous_generation_is_parked(
    tmp_path: Path,
) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    marker_path = Path(tx.candidate_path) / ".iphone-backup-generation.json"
    marker_path.write_text("{corrupt")

    with pytest.raises(NeedsOperatorError):
        manager.recover()

    assert read_marker(Path(tx.active_path)).generation_uuid == tx.previous_uuid
    assert not Path(tx.rollback_path).exists()
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR


def test_rollback_checks_full_candidate_identity_before_displacing_source(
    tmp_path: Path,
) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.CANDIDATE_REJECT_INTENT)
    marker = read_marker(Path(tx.candidate_path))
    update_marker(
        Path(tx.candidate_path),
        replace(marker, slot=Slot.B),
        expected_generation_uuid=tx.candidate_uuid,
        expected_transaction_id=tx.transaction_id,
    )

    with pytest.raises(NeedsOperatorError):
        manager.recover()

    assert read_marker(Path(tx.candidate_path)).slot is Slot.B
    assert Path(tx.candidate_path).is_dir()
    assert not Path(tx.rejected_path).exists()


def test_operator_can_confirm_precommit_rollback_to_verified_previous_generation(
    tmp_path: Path,
) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    previous_uuid = tx.previous_uuid
    assert previous_uuid is not None
    current = store.load().transaction
    assert current is not None
    with pytest.raises(NeedsOperatorError):
        manager._operator(current, "simulated pre-commit ambiguity")

    assert manager.resolve_operator_state(tx.transaction_id, "rollback") == "rolled_back"
    assert read_marker(Path(tx.active_path)).generation_uuid == previous_uuid
    assert read_marker(Path(tx.rejected_path)).generation_uuid == tx.candidate_uuid
    assert store.load().transaction is None


def test_operator_can_only_resume_forward_after_commit(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    active_checks = 0

    def flaky_verifier(path: Path, device_udid: str):
        nonlocal active_checks
        if Path(path) == Path(tx.active_path):
            active_checks += 1
            if active_checks >= 2:
                raise RuntimeError("temporary verification failure")
        return read_marker(path).verification

    manager.verification_runner = flaky_verifier
    with pytest.raises(NeedsOperatorError):
        manager.promote()

    state = store.load()
    assert state.transaction is not None
    assert state.transaction.operator_resume_phase is TransactionPhase.COMMITTED
    with pytest.raises(TransactionError, match="cannot be rolled back"):
        manager.resolve_operator_state(tx.transaction_id, "rollback")

    manager.verification_runner = lambda path, udid: read_marker(path).verification
    assert manager.resolve_operator_state(tx.transaction_id, "resume") == "committed"
    assert store.load().transaction is None
    assert read_marker(Path(tx.active_path)).generation_uuid == tx.candidate_uuid


def test_operator_can_confirm_writer_stop_after_startup_identity_was_not_persisted(
    tmp_path: Path,
) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    # Return to a PREPARING transaction with an ambiguous start handshake.
    current = replace(
        current,
        phase=TransactionPhase.PREPARING,
        writer_state=WriterState.STARTING,
        writer_pgid=None,
    )
    store.update(lambda state: replace(state, transaction=current))
    manager.confirm_writer_stopped(tx.transaction_id)
    assert store.load().transaction.writer_state is WriterState.STOPPED


def test_resume_preserves_retirement_phase_after_operator_intervention(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.OLD_PARKED)
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.COMMITTED)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.RETIRE_INTENT)
    Path(tx.quarantine_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.rollback_path), Path(tx.quarantine_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.RETIRING)

    store.update(lambda state: replace(
        state,
        transaction=replace(
            state.transaction,
            phase=TransactionPhase.NEEDS_OPERATOR,
            operator_resume_phase=TransactionPhase.RETIRING,
            recovery_note="temporary verification failure",
        ),
    ))
    assert manager.resolve_operator_state(tx.transaction_id, "resume") == "committed"
    assert not Path(tx.quarantine_path).exists()
    assert store.load().transaction is None


def test_missing_committed_active_generation_latches_needs_operator(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.SWAP_INTENT)
    Path(tx.rollback_path).parent.mkdir(parents=True)
    durable_rename(root, Path(tx.active_path), Path(tx.rollback_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.OLD_PARKED)
    durable_rename(root, Path(tx.candidate_path), Path(tx.active_path))
    current = store.load().transaction
    assert current is not None
    manager._phase(current, TransactionPhase.COMMITTED)
    lost_active = tmp_path / "lost-active-generation"
    Path(tx.active_path).rename(lost_active)

    with pytest.raises(NeedsOperatorError, match="active generation path is missing or unsafe"):
        manager._continue_retirement(store.load().transaction)
    persisted = store.load().transaction
    assert persisted is not None
    assert persisted.phase is TransactionPhase.NEEDS_OPERATOR
    assert Path(tx.rollback_path).is_dir()
    assert lost_active.is_dir()


def test_rollback_can_reject_marked_candidate_without_promotion_durability(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    candidate = Path(tx.candidate_path)
    marker = read_marker(candidate)
    update_marker(
        candidate,
        replace(marker, durability=None),
        expected_generation_uuid=marker.generation_uuid,
        expected_transaction_id=marker.transaction_id,
    )
    store.update(lambda state: replace(
        state,
        transaction=replace(
            state.transaction,
            phase=TransactionPhase.NEEDS_OPERATOR,
            operator_resume_phase=TransactionPhase.PREPARING,
            durability=None,
            recovery_note="registration interrupted before durability evidence",
        ),
    ))

    assert manager.resolve_operator_state(tx.transaction_id, "rollback") == "rolled_back"
    assert Path(tx.rejected_path).is_dir()
    assert Path(tx.active_path).is_dir()
    assert store.load().transaction is None

@pytest.mark.parametrize("phase", [TransactionPhase.CANDIDATE_READY, TransactionPhase.SWAP_INTENT])
def test_receiptless_unapplied_candidate_latches_needs_operator_once(
    tmp_path: Path, phase: TransactionPhase
) -> None:
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    if phase is TransactionPhase.SWAP_INTENT:
        current = store.load().transaction
        assert current is not None
        manager._phase(current, TransactionPhase.SWAP_INTENT)
    calls = 0

    def missing_receipt(path: Path, device_udid: str):
        nonlocal calls
        if Path(path) == Path(tx.candidate_path):
            calls += 1
            raise CompletionReceiptMissingError("receipt absent")
        return read_marker(path).verification

    manager.verification_runner = missing_receipt
    with pytest.raises(NeedsOperatorError, match="staged candidate lacks completion receipt"):
        manager.recover()
    state = store.load().transaction
    assert state is not None and state.phase is TransactionPhase.NEEDS_OPERATOR
    assert state.recovery_note == "staged candidate lacks completion receipt; swap not applied"
    assert Path(tx.active_path).is_dir()
    assert Path(tx.candidate_path).is_dir()
    assert not Path(tx.rollback_path).exists()
    with pytest.raises(NeedsOperatorError, match="staged candidate lacks completion receipt"):
        manager.recover()
    assert calls == 1


def test_abandon_unapplied_swap_removes_only_candidate_and_clears_journal(tmp_path: Path) -> None:
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path)
        else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()
    manager.verification_runner = lambda path, udid: read_marker(path).verification
    assert manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap") == "unapplied-swap-abandoned"
    assert Path(tx.active_path).is_dir()
    assert not Path(tx.candidate_path).exists()
    assert store.load().transaction is None


@pytest.mark.parametrize("ambiguity", ["missing-active", "rollback-present"])
def test_abandon_unapplied_swap_refuses_missing_or_ambiguous_predecessor(
    tmp_path: Path, ambiguity: str
) -> None:
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path)
        else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()
    if ambiguity == "missing-active":
        Path(tx.active_path).rename(tmp_path / "displaced-active")
    else:
        make_generation(
            Path(tx.rollback_path), generation_uuid=str(uuid4()),
            transaction_id=str(uuid4())
        )
    with pytest.raises(NeedsOperatorError, match="active predecessor is missing or swap state is ambiguous"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    assert Path(tx.candidate_path).is_dir()
    assert store.load().transaction is not None
    if ambiguity == "rollback-present":
        assert Path(tx.rollback_path).is_dir()


def test_registration_refuses_previous_generation_without_fresh_payload_audit(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    txid = str(uuid4())
    candidate_uuid = str(uuid4())
    previous_uuid = str(uuid4())
    candidate_path = root / ".staging" / txid
    active_path = root / "A" / "Backup"
    rollback_path = root / ".rollback" / txid
    rejected_path = root / ".rejected" / txid
    quarantine_path = root / ".quarantine" / txid
    make_generation(
        active_path,
        generation_uuid=previous_uuid,
        transaction_id=str(uuid4()),
        full_backup=True,
    )
    make_generation(
        root / "B" / "Backup" / "test-device",
        generation_uuid=str(uuid4()),
        transaction_id=str(uuid4()),
        slot=Slot.B,
        full_backup=True,
    )
    store = StateStore(make_store_config(tmp_path))

    def verifier(path: Path, _device_udid: str):
        if Path(path) == active_path:
            return VerificationEvidence(
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=datetime.now(timezone.utc),
                file_count=2,
                manifest_ok=True,
            )
        return read_marker(Path(path)).verification

    manager = TransactionManager(root, store, FakeStorageGuard(root), verification_runner=verifier)
    tx = TransactionRecord(
        transaction_id=txid,
        slot=Slot.A,
        phase=TransactionPhase.PREPARING,
        candidate_path=str(candidate_path),
        active_path=str(active_path),
        rollback_path=str(rollback_path),
        rejected_path=str(rejected_path),
        quarantine_path=str(quarantine_path),
        candidate_uuid=candidate_uuid,
        device_udid="test-device",
        full_backup=True,
        previous_uuid=previous_uuid,
    )
    manager.begin_preparing(tx)
    manager.mark_writer_starting(tx.transaction_id)
    manager.mark_writer_running(tx.transaction_id, 12345)
    manager.mark_writer_stopped(tx.transaction_id)
    candidate_path.parent.mkdir(parents=True)
    make_generation(
        candidate_path,
        generation_uuid=candidate_uuid,
        transaction_id=txid,
        full_backup=True,
    )

    with pytest.raises(NeedsOperatorError, match="previous generation failed fresh"):
        manager.register_candidate(tx)
    state_tx = store.load().transaction
    assert state_tx is not None and state_tx.phase is TransactionPhase.NEEDS_OPERATOR
    assert candidate_path.is_dir()
    assert active_path.is_dir()
    assert not rollback_path.exists()


def test_candidate_rejects_encrypted_manifest_only_marker_at_acceptance_gate(tmp_path: Path) -> None:
    manager, _store, _root, tx = setup_transaction(tmp_path)
    candidate = Path(tx.candidate_path)
    marker = read_marker(candidate)
    update_marker(
        candidate,
        replace(marker, verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc), file_count=2, manifest_ok=True,
        )),
        expected_generation_uuid=tx.candidate_uuid,
        expected_transaction_id=tx.transaction_id,
    )
    with pytest.raises(NeedsOperatorError, match="candidate lacks"):
        manager._assert_candidate(tx, tx.candidate_path)


def test_candidate_accepts_physical_restore_only_with_payload_audit_evidence(tmp_path: Path) -> None:
    manager, _store, _root, tx = setup_transaction(tmp_path)
    candidate = Path(tx.candidate_path)
    marker = read_marker(candidate)
    physical = VerificationEvidence(
        level=VerificationLevel.PHYSICAL_RESTORE,
        verified_at=datetime.now(timezone.utc), file_count=2,
        manifest_ok=True, payload_audit_ok=True,
    )
    update_marker(
        candidate, replace(marker, verification=physical),
        expected_generation_uuid=tx.candidate_uuid,
        expected_transaction_id=tx.transaction_id,
    )
    manager.verification_runner = lambda path, udid: physical if Path(path) == candidate else read_marker(path).verification
    manager._assert_candidate(tx, tx.candidate_path)
    manager._verify_candidate(tx, tx.candidate_path)


def test_needs_operator_resume_rejects_encrypted_manifest_only_active_candidate(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    active_checks = 0

    def flaky_verifier(path: Path, device_udid: str):
        nonlocal active_checks
        if Path(path) == Path(tx.active_path):
            active_checks += 1
            if active_checks >= 2:
                raise RuntimeError("simulated post-commit verification interruption")
        return read_marker(path).verification

    manager.verification_runner = flaky_verifier
    with pytest.raises(NeedsOperatorError):
        manager.promote()
    current = store.load().transaction
    assert current is not None and current.phase is TransactionPhase.NEEDS_OPERATOR
    assert current.operator_resume_phase is TransactionPhase.COMMITTED

    active = Path(tx.active_path)
    marker = read_marker(active)
    update_marker(
        active,
        replace(marker, verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc), file_count=2, manifest_ok=True,
        )),
        expected_generation_uuid=tx.candidate_uuid,
        expected_transaction_id=tx.transaction_id,
    )
    manager.verification_runner = lambda path, udid: read_marker(path).verification
    with pytest.raises(NeedsOperatorError):
        manager.resolve_operator_state(tx.transaction_id, "resume")
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR


def test_fresh_candidate_encrypted_manifest_only_evidence_is_rejected(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    encrypted_only = VerificationEvidence(
        level=VerificationLevel.ENCRYPTED_MANIFEST,
        verified_at=datetime.now(timezone.utc), file_count=2, manifest_ok=True,
    )
    manager.verification_runner = lambda path, udid: encrypted_only
    with pytest.raises(NeedsOperatorError, match="fresh PAYLOAD_AUDIT"):
        manager._verify_candidate(tx, tx.candidate_path)
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR


def test_non_target_fallback_rejects_encrypted_manifest_only_marker(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    fallback_root = root / "B" / "Backup"
    fallback = fallback_root / "test-device"
    marker = read_marker(fallback)
    update_marker(
        fallback,
        replace(marker, verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc), file_count=2, manifest_ok=True,
        )),
        expected_generation_uuid=marker.generation_uuid,
        expected_transaction_id=marker.transaction_id,
    )
    # Keep this a distinct regression for the encrypted-manifest-only marker.
    assert read_marker(fallback).verification.level is VerificationLevel.ENCRYPTED_MANIFEST
    current = store.load().transaction
    assert current is not None
    manager._fallback_audit_memo.discard(current.transaction_id)
    warnings = []
    manager.alert_on_fallback_warning = warnings.append
    active_before = snapshot_tree(Path(tx.active_path))
    candidate_before = snapshot_tree(Path(tx.candidate_path))
    other_slot_before = snapshot_tree(fallback_root)

    with pytest.raises(TransactionError, match="other slot B is not a verified accepted backup") as raised:
        manager._verify_other_slot_fallback(current)

    assert classify_error(raised.value) == "needs_operator"
    assert len(warnings) == 1 and "needs attention" in warnings[0]
    assert snapshot_tree(Path(tx.active_path)) == active_before
    assert snapshot_tree(Path(tx.candidate_path)) == candidate_before
    assert snapshot_tree(fallback_root) == other_slot_before
    after = store.load().transaction
    assert after is not None
    assert after.recovery_note == warnings[0]
    assert after.recovery_reason is RecoveryReason.FALLBACK_ATTENTION
    assert after.phase is current.phase


def test_needs_operator_rollback_rejects_encrypted_manifest_only_previous_generation(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    with pytest.raises(NeedsOperatorError, match="simulated operator state"):
        manager._operator(current, "simulated operator state")
    active = Path(tx.active_path)
    marker = read_marker(active)
    update_marker(
        active,
        replace(marker, verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc), file_count=2, manifest_ok=True,
        )),
        expected_generation_uuid=tx.previous_uuid,
        expected_transaction_id=marker.transaction_id,
    )
    with pytest.raises(NeedsOperatorError, match="previous generation lacks required verification"):
        manager.resolve_operator_state(tx.transaction_id, "rollback")
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR


def test_abandon_unapplied_swap_rejects_encrypted_manifest_only_previous_generation(tmp_path: Path) -> None:
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path)
        else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError, match="staged candidate lacks completion receipt"):
        manager.recover()
    active = Path(tx.active_path)
    marker = read_marker(active)
    update_marker(
        active,
        replace(marker, verification=VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc), file_count=2, manifest_ok=True,
        )),
        expected_generation_uuid=tx.previous_uuid,
        expected_transaction_id=marker.transaction_id,
    )
    manager.verification_runner = lambda path, udid: read_marker(path).verification
    with pytest.raises(NeedsOperatorError, match="previous generation lacks required verification"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    assert Path(tx.candidate_path).is_dir()
    assert store.load().transaction.phase is TransactionPhase.NEEDS_OPERATOR



def test_fallback_resolution_preserves_case_insensitive_device_directory(tmp_path: Path) -> None:
    manager, _store, root, tx = setup_transaction(tmp_path)
    fallback = root / "B" / "Backup" / "test-device"
    renamed = root / "B" / "Backup" / "TEST-DEVICE"
    fallback.rename(renamed)
    manager._verify_other_slot_fallback(tx)
    assert renamed.is_dir()
    assert not fallback.exists()


def test_abandon_unapplied_swap_retry_finishes_after_candidate_was_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path)
        else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()

    def delete_then_interrupt(path, generation_uuid, slot):
        shutil.rmtree(path)
        raise OSError("simulated interruption after deletion")

    monkeypatch.setattr(manager, "_delete_generation_tree", delete_then_interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    pending = store.load().transaction
    assert pending is not None
    assert pending.recovery_note == "abandonment in progress"
    assert pending.operator_resume_phase is TransactionPhase.CANDIDATE_READY or pending.operator_resume_phase is TransactionPhase.SWAP_INTENT
    assert not Path(tx.candidate_path).exists()

    monkeypatch.undo()
    assert manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap") == "unapplied-swap-abandoned"
    assert Path(tx.active_path).is_dir()
    assert store.load().transaction is None


def test_legacy_staged_promotion_uses_predecessor_when_peer_fallback_is_unavailable(tmp_path: Path) -> None:
    manager, store, root, tx = setup_transaction(tmp_path)
    # A second sibling makes the slot layout ambiguous for the configured device.
    (root / "B" / "Backup" / "other-device").mkdir()
    current = store.load().transaction
    assert current is not None
    manager._fallback_audit_memo.discard(current.transaction_id)
    warnings = []
    manager.alert_on_fallback_warning = warnings.append
    active_before = snapshot_tree(Path(tx.active_path))
    candidate_before = snapshot_tree(Path(tx.candidate_path))
    other_slot_before = snapshot_tree(root / "B" / "Backup")

    with pytest.raises(TransactionError, match="other slot B is not a verified accepted backup") as raised:
        manager._verify_other_slot_fallback(current)
    assert classify_error(raised.value) == "needs_operator"
    after = store.load().transaction
    assert after is not None and after.phase is current.phase
    assert after.recovery_note and "cannot resolve non-target slot path" in after.recovery_note
    assert after.recovery_reason is RecoveryReason.FALLBACK_ATTENTION
    assert len(warnings) == 1 and warnings[0] == after.recovery_note

    # This is a legacy staged transaction: its target predecessor remains
    # independently recoverable through the rollback path, so peer fallback
    # validation is reserved for in-place writes only.
    assert manager.promote() == "committed"
    assert read_marker(Path(tx.active_path)).generation_uuid == tx.candidate_uuid
    assert snapshot_tree(root / "B" / "Backup") == other_slot_before
    assert store.load().transaction is None
    assert store.load().last_fallback_warning == after.recovery_note


def test_fallback_warning_survives_phase_changes_and_journal_clear(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    warned = replace(
        current,
        recovery_note="non-target slot B needs attention: damaged",
        recovery_reason=RecoveryReason.FALLBACK_ATTENTION,
    )
    manager._persist(warned)
    state = store.load()
    assert state.last_fallback_warning == warned.recovery_note
    advanced = manager._phase(warned, TransactionPhase.SWAP_INTENT)
    assert advanced.recovery_note == warned.recovery_note
    manager._clear_done(advanced)
    cleared = store.load()
    assert cleared.transaction is None
    assert cleared.last_fallback_warning == warned.recovery_note


def test_abandonment_note_survives_predecessor_verification_failure(tmp_path: Path) -> None:
    from iphone_backup.verification import CompletionReceiptMissingError
    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path) else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()
    manager.verification_runner = lambda *_args: (_ for _ in ()).throw(RuntimeError("predecessor audit failed"))
    with pytest.raises(NeedsOperatorError):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    pending = store.load().transaction
    assert pending is not None
    assert pending.recovery_note == "staged candidate lacks completion receipt; swap not applied"
    assert pending.recovery_reason is RecoveryReason.RECEIPT_MISSING_SWAP


def test_fallback_warning_is_carried_into_candidate_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, store, _root, _tx = setup_transaction(tmp_path, register=False)
    preparing = store.load().transaction
    assert preparing is not None and preparing.phase is TransactionPhase.PREPARING
    def warn(_tx):
        manager._persist(replace(
            _tx,
            recovery_note="non-target slot B needs attention: ambiguous layout",
            recovery_reason=RecoveryReason.FALLBACK_ATTENTION,
        ))
    monkeypatch.setattr(manager, "_verify_other_slot_fallback", warn)
    manager.register_candidate(preparing)
    ready = store.load().transaction
    assert ready is not None and ready.phase is TransactionPhase.CANDIDATE_READY
    assert ready.recovery_note == "non-target slot B needs attention: ambiguous layout"
    assert store.load().last_fallback_warning == ready.recovery_note


def test_clean_fallback_recheck_explicitly_clears_persisted_warning(tmp_path: Path) -> None:
    manager, store, _root, tx = setup_transaction(tmp_path)
    warning = "non-target slot B needs attention: damaged"
    store.update(lambda state: replace(state, last_fallback_warning=warning))
    current = store.load().transaction
    assert current is not None
    manager._fallback_audit_memo.discard(current.transaction_id)
    manager._verify_other_slot_fallback(current)
    assert store.load().last_fallback_warning is None


@pytest.mark.parametrize("failure", ["open", "fsync"])
def test_abandon_absent_candidate_fails_closed_when_parent_barrier_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import shutil
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path)
        else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()

    def delete_then_interrupt(path, generation_uuid, slot):
        shutil.rmtree(path)
        raise OSError("interrupted after candidate removal")

    monkeypatch.setattr(manager, "_delete_generation_tree", delete_then_interrupt)
    with pytest.raises(OSError, match="interrupted after candidate removal"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    assert not Path(tx.candidate_path).exists()
    assert store.load().transaction is not None

    if failure == "open":
        def fail_open(_parent):
            raise OSError("parent open denied")
        monkeypatch.setattr(manager, "_open_parent_for_generation", fail_open)
    else:
        def open_parent(parent):
            return os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        monkeypatch.setattr(manager, "_open_parent_for_generation", open_parent)
        expected_parent = Path(tx.candidate_path).parent.stat()
        original_fsync = os.fsync
        def fail_fsync(fd):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (expected_parent.st_dev, expected_parent.st_ino):
                raise OSError("parent fsync denied")
            return original_fsync(fd)
        monkeypatch.setattr("iphone_backup.transaction.os.fsync", fail_fsync)

    with pytest.raises(NeedsOperatorError, match="parent durability|durably sync"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    pending = store.load().transaction
    assert pending is not None
    assert pending.recovery_note == "abandonment in progress"


def test_abandon_retry_finishes_empty_markerless_candidate_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    from iphone_backup.verification import CompletionReceiptMissingError

    manager, store, _root, tx = setup_transaction(tmp_path)
    manager.verification_runner = lambda path, udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path) == Path(tx.candidate_path)
        else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError):
        manager.recover()

    original_rmdir = os.rmdir
    interrupted = False
    def interrupt_final_rmdir(path, *args, **kwargs):
        nonlocal interrupted
        if not interrupted and str(path) == Path(tx.candidate_path).name:
            interrupted = True
            raise OSError("interrupted after marker unlink")
        return original_rmdir(path, *args, **kwargs)

    monkeypatch.setattr("iphone_backup.transaction.os.rmdir", interrupt_final_rmdir)
    with pytest.raises(NeedsOperatorError, match="cannot safely retire"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap")
    candidate = Path(tx.candidate_path)
    assert candidate.is_dir()
    assert list(candidate.iterdir()) == []
    pending = store.load().transaction
    assert pending is not None and pending.recovery_note == "abandonment in progress"

    monkeypatch.setattr("iphone_backup.transaction.os.rmdir", original_rmdir)
    assert manager.resolve_operator_state(tx.transaction_id, "abandon-unapplied-swap") == "unapplied-swap-abandoned"
    assert not candidate.exists()
    assert store.load().transaction is None


def test_damaged_fallback_alerts_once_and_clean_recheck_clears_warning(
    tmp_path: Path,
) -> None:
    manager, store, root, _tx = setup_transaction(tmp_path)
    fallback = root / "B" / "Backup" / "test-device"
    original_marker = read_marker(fallback)
    (fallback / ".iphone-backup-generation.json").unlink()
    sent: list[str] = []
    manager.alert_on_fallback_warning = sent.append

    current = store.load().transaction
    assert current is not None
    manager._fallback_audit_memo.discard(current.transaction_id)
    with pytest.raises(TransactionError):
        manager._verify_other_slot_fallback(current)
    assert len(sent) == 1
    assert store.load().last_fallback_warning is not None

    write_marker(fallback, original_marker)
    current = store.load().transaction
    assert current is not None
    manager._fallback_audit_memo.discard(current.transaction_id)
    manager._verify_other_slot_fallback(current)
    assert len(sent) == 1
    assert store.load().last_fallback_warning is None

@pytest.mark.parametrize("failure",["unresolvable","missing"])
def test_adopted_non_target_slot_problem_is_reported_without_previous_uuid(tmp_path: Path, failure: str) -> None:
    manager,store,root,tx=setup_transaction(tmp_path,with_previous=False)
    manager.bootstrap_in_progress = False
    if failure=="unresolvable":
        (root/"B"/"Backup"/"test-device").mkdir(parents=True)
        (root/"B"/"Backup"/"other-device").mkdir()
    else:
        assert not (root/"B"/"Backup").exists()
    current=store.load().transaction
    assert current is not None and current.previous_uuid is None
    manager._fallback_audit_memo.discard(current.transaction_id)
    with pytest.raises(TransactionError):
        manager._verify_other_slot_fallback(current)
    warning=store.load().last_fallback_warning
    assert warning is not None and "non-target slot B needs attention" in warning
    assert ("cannot resolve" in warning) if failure=="unresolvable" else ("is missing" in warning)


def test_successful_fallback_recheck_clears_warning_across_next_phase_change(tmp_path: Path) -> None:
    manager,store,_root,_tx=setup_transaction(tmp_path)
    current=store.load().transaction; assert current is not None
    manager._persist(replace(
        current,
        recovery_note="non-target slot B needs attention: stale warning",
        recovery_reason=RecoveryReason.FALLBACK_ATTENTION,
    ))
    manager._fallback_audit_memo.discard(current.transaction_id)
    manager._verify_other_slot_fallback(store.load().transaction)
    assert store.load().last_fallback_warning is None
    clean_tx=store.load().transaction; assert clean_tx is not None and clean_tx.recovery_note is None
    manager._phase(clean_tx,TransactionPhase.SWAP_INTENT)
    assert store.load().last_fallback_warning is None


def test_rollback_refused_while_abandonment_interrupted_and_retry_can_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from iphone_backup.verification import CompletionReceiptMissingError
    manager,store,_root,tx=setup_transaction(tmp_path)
    manager.verification_runner=lambda path,udid: (
        (_ for _ in ()).throw(CompletionReceiptMissingError("receipt absent"))
        if Path(path)==Path(tx.candidate_path) else read_marker(path).verification
    )
    with pytest.raises(NeedsOperatorError): manager.recover()
    def delete_then_interrupt(path,generation_uuid,slot):
        shutil.rmtree(path); raise OSError("interrupted after deletion")
    monkeypatch.setattr(manager,"_delete_generation_tree",delete_then_interrupt)
    with pytest.raises(OSError,match="interrupted after deletion"):
        manager.resolve_operator_state(tx.transaction_id,"abandon-unapplied-swap")
    assert not Path(tx.candidate_path).exists()
    with pytest.raises(NeedsOperatorError,match="re-run resolve.*abandon-unapplied-swap"):
        manager.resolve_operator_state(tx.transaction_id,"rollback")
    monkeypatch.undo()
    assert manager.resolve_operator_state(tx.transaction_id,"abandon-unapplied-swap")=="unapplied-swap-abandoned"

@pytest.mark.parametrize("phase", [TransactionPhase.NEW_INSTALLED, TransactionPhase.INSTALLED_VERIFIED])
def test_first_full_a_in_place_restart_commits_and_schedules_b(
    tmp_path: Path, phase: TransactionPhase
) -> None:
    from iphone_backup.scheduler import SchedulerPolicy, plan_next_backup

    manager, store, root, tx = setup_transaction(tmp_path, with_previous=False)
    candidate = Path(tx.candidate_path)
    active = Path(tx.active_path)
    active.parent.mkdir(parents=True, exist_ok=True)
    candidate.rename(active)
    current = store.load().transaction
    assert current is not None
    in_place = replace(
        current,
        candidate_path=tx.active_path,
        phase=phase,
        previous_uuid=None,
        writer_state=WriterState.STOPPED,
    )
    manager._persist(in_place)

    # A new process must reconstruct the one permitted empty-peer bootstrap
    # exception while the first Full A is installed but not yet committed.
    restarted = TransactionManager(
        root,
        store,
        FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    assert restarted.bootstrap_in_progress is False
    assert restarted.recover() == "committed"
    assert restarted.bootstrap_in_progress is True
    assert store.load().transaction is None
    scheduler = store.load().scheduler
    assert scheduler.last_full_a_at is not None
    assert scheduler.last_success_at is not None
    assert scheduler.last_full_b_at is None
    assert scheduler.bootstrap_completed_at is None

    next_plan = plan_next_backup(scheduler, scheduler.last_success_at, SchedulerPolicy())
    assert next_plan.slot is Slot.B
    assert next_plan.full is True
    assert next_plan.due is True
    assert store.load().last_fallback_warning is None

def test_in_place_preparing_predecessor_marker_is_not_mistaken_for_candidate(
    tmp_path: Path,
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path, with_previous=True)
    predecessor = Path(tx.active_path)
    predecessor_before = snapshot_tree(predecessor)
    current = store.load().transaction
    assert current is not None
    manager._persist(replace(
        current,
        candidate_path=tx.active_path,
        phase=TransactionPhase.PREPARING,
        writer_state=WriterState.NOT_STARTED,
        writer_pgid=None,
        writer_boot_id=None,
    ))

    restarted = TransactionManager(
        root, store, FakeStorageGuard(root),
        verification_runner=lambda path, device_udid: read_marker(path).verification,
    )
    assert restarted.recover() == "aborted"
    assert snapshot_tree(predecessor) == predecessor_before
    assert store.load().transaction is None


def test_in_place_prewrite_gate_runs_fresh_peer_payload_verification(
    tmp_path: Path,
) -> None:
    manager, store, root, tx = setup_transaction(tmp_path, with_previous=True)
    in_place = replace(tx, candidate_path=tx.active_path)
    manager._persist(in_place)
    manager._fallback_audit_memo.discard(tx.transaction_id)
    calls = []

    def fresh_verify(path: Path, device_udid: str) -> VerificationEvidence:
        calls.append((Path(path), device_udid))
        return read_marker(path).verification

    manager.verification_runner = fresh_verify
    active_before = snapshot_tree(Path(tx.active_path))
    peer = root / "B" / "Backup" / "test-device"

    manager.verify_other_slot_fallback_before_write(in_place)

    assert calls == [(peer, "test-device")]
    assert snapshot_tree(Path(tx.active_path)) == active_before
    assert store.load().transaction is not None

def test_abandon_in_place_wip_open_failure_is_needs_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.transaction as transaction_module

    manager, store, _root, tx = setup_transaction(tmp_path)
    current = store.load().transaction
    assert current is not None
    needs_operator = replace(
        current,
        candidate_path=tx.active_path,
        phase=TransactionPhase.NEEDS_OPERATOR,
        operator_resume_phase=TransactionPhase.INSTALLED_VERIFIED,
        recovery_note="in-place verification failed",
        recovery_reason=RecoveryReason.IN_PLACE_VERIFICATION_FAILED,
        previous_uuid=None,
    )
    manager._persist(needs_operator)

    target = Path(tx.active_path)
    real_open = transaction_module.os.open

    def fail_target_open(path, flags, *args, **kwargs):
        if Path(path) == target:
            raise OSError("simulated directory open failure")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(transaction_module.os, "open", fail_target_open)
    with pytest.raises(NeedsOperatorError, match="could not safely open in-place WIP directory"):
        manager.resolve_operator_state(tx.transaction_id, "abandon-in-place-wip")

    pending = store.load().transaction
    assert pending is not None
    assert pending.recovery_reason is RecoveryReason.ABANDONMENT_IN_PROGRESS
    assert target.is_dir()

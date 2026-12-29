import threading
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import replace

import pytest

from iphone_backup.models import PersistentState
from iphone_backup.state_store import (
    StateConflictError,
    StateCorruptError,
    StateStore,
    StateStoreError,
)


def make_store_config(tmp_path: Path):
    """Minimal config exposing the isolated layout paths under tmp_path."""
    from types import SimpleNamespace
    root = tmp_path / "iPhone-Backups"
    return SimpleNamespace(
        backup_root=root, storage_mountpoint=tmp_path,
        state_directory=tmp_path / "internal" / "state",
        lock_path=tmp_path / "internal" / "state" / "runner.lock",
        coordinator_directory=root / "Coordinator",
        coordinator_state_path=root / "Coordinator" / "coordinator.json",
        coordinator_lock_path=root / "Coordinator" / "run.lock",
        slot_a_backup_directory=root / "A" / "Backup",
        slot_a_state_directory=root / "A" / "State",
        slot_a_logs_directory=root / "A" / "Logs",
        slot_b_backup_directory=root / "B" / "Backup",
        slot_b_state_directory=root / "B" / "State",
        slot_b_logs_directory=root / "B" / "Logs",
        attempt_deadline_hours=48, retry_backoff_base_seconds=60,
        retry_backoff_max_seconds=3600,
    )


def test_missing_state_loads_initial_value_and_first_save_uses_revision_one(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    assert store.load() == PersistentState()
    saved = store.save(PersistentState(), expected_revision=None)
    assert saved.revision == 1
    assert store.load() == saved


def test_compare_and_swap_rejects_stale_revision(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    first = store.save(PersistentState(), expected_revision=None)
    with pytest.raises(StateConflictError, match="state revision mismatch"):
        store.save(PersistentState(), expected_revision=None)
    second = store.save(first, expected_revision=first.revision)
    assert second.revision == 2


def test_update_serializes_concurrent_writers(tmp_path: Path) -> None:
    config = make_store_config(tmp_path)
    path = config.coordinator_state_path
    workers = 5
    iterations = 8
    errors: list[BaseException] = []

    def work() -> None:
        try:
            store = StateStore(config)
            for _ in range(iterations):
                store.update(lambda state: state)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    assert StateStore(config).load().revision == workers * iterations


def test_state_symlink_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    config = make_store_config(tmp_path)
    store = StateStore(config)
    config.coordinator_directory.mkdir(parents=True, exist_ok=True)
    target.write_text("{}")
    state = config.coordinator_state_path
    state.symlink_to(target)
    with pytest.raises(StateCorruptError, match="single-link regular file"):
        store.load()


def test_malformed_json_is_rejected_without_overwriting(tmp_path: Path) -> None:
    config = make_store_config(tmp_path)
    path = config.coordinator_state_path
    store = StateStore(config)
    config.coordinator_directory.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken")
    with pytest.raises(StateCorruptError, match="not valid JSON"):
        store.update(lambda state: state)
    assert path.read_text() == "{broken"


def test_state_store_rejects_symlinked_state_directory(tmp_path: Path) -> None:
    outside = tmp_path / "external"
    outside.mkdir()
    config = make_store_config(tmp_path)
    config.coordinator_directory.parent.mkdir(parents=True, exist_ok=True)
    config.coordinator_directory.symlink_to(outside, target_is_directory=True)
    with pytest.raises(StateStoreError, match="coordinator lock operation failed"):
        StateStore(config).load()
    assert list(outside.iterdir()) == []


def test_state_store_detects_directory_symlink_swap_after_construction(tmp_path: Path) -> None:
    config = make_store_config(tmp_path)
    state_directory = config.coordinator_directory
    state_directory.mkdir(parents=True)
    outside = tmp_path / "external"
    outside.mkdir()
    store = StateStore(config)

    parked = tmp_path / "Coordinator-real"
    state_directory.rename(parked)
    state_directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(StateStoreError):
        store.load()

    assert list(outside.iterdir()) == []
    assert parked.is_dir()


def test_state_store_rejects_oversized_update_without_replacing_existing_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.state_store as state_store_module

    config = make_store_config(tmp_path)
    path = config.coordinator_state_path
    store = StateStore(config)
    store.save(PersistentState(), expected_revision=None)
    original = path.read_bytes()
    monkeypatch.setattr(state_store_module, "MAX_STATE_BYTES", len(original))

    with pytest.raises(StateStoreError, match="encoded coordinator state exceeds"):
        store.update(
            lambda state: replace(
                state,
                last_storage_alert_at=datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc),
            )
        )

    assert path.read_bytes() == original
    assert store.load().revision == 1


def test_state_store_reports_persisted_state_without_substituting_defaults(tmp_path: Path) -> None:
    config = make_store_config(tmp_path)
    path = config.coordinator_state_path
    store = StateStore(config)
    assert store.has_persisted_state() is False
    store.save(PersistentState(), expected_revision=None)
    assert store.has_persisted_state() is True


def test_state_store_save_preserves_last_fallback_warning(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    original = PersistentState(last_fallback_warning="non-target slot B needs attention")
    saved = store.save(original, expected_revision=None)
    assert saved.last_fallback_warning == original.last_fallback_warning
    assert store.load().last_fallback_warning == original.last_fallback_warning


def test_update_preserves_fallback_warning_by_default_and_explicitly_clears(tmp_path: Path) -> None:
    store = StateStore(make_store_config(tmp_path))
    initial = store.save(PersistentState(last_fallback_warning="non-target slot B needs attention"), expected_revision=None)
    preserved = store.update(lambda state: PersistentState(
        revision=state.revision, scheduler=state.scheduler, transaction=state.transaction,
        last_storage_alert_at=state.last_storage_alert_at,
        last_full_backup_alert_at=state.last_full_backup_alert_at,
        pending_settings_audit=state.pending_settings_audit,
    ))
    assert preserved.last_fallback_warning == initial.last_fallback_warning
    cleared = store.update(lambda state: replace(state, last_fallback_warning=None), clear_fallback_warning=True)
    assert cleared.last_fallback_warning is None

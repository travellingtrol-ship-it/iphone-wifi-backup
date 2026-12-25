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


def test_missing_state_loads_initial_value_and_first_save_uses_revision_one(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    assert store.load() == PersistentState()
    saved = store.save(PersistentState(), expected_revision=None)
    assert saved.revision == 1
    assert store.load() == saved


def test_compare_and_swap_rejects_stale_revision(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    first = store.save(PersistentState(), expected_revision=None)
    with pytest.raises(StateConflictError, match="state revision changed"):
        store.save(PersistentState(), expected_revision=None)
    second = store.save(first, expected_revision=first.revision)
    assert second.revision == 2


def test_update_serializes_concurrent_writers(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    workers = 5
    iterations = 8
    errors: list[BaseException] = []

    def work() -> None:
        try:
            store = StateStore(path)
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
    assert StateStore(path).load().revision == workers * iterations


def test_state_symlink_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text("{}")
    state = tmp_path / "state.json"
    state.symlink_to(target)
    with pytest.raises(StateCorruptError, match="single-link regular file"):
        StateStore(state).load()


def test_malformed_json_is_rejected_without_overwriting(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{broken")
    with pytest.raises(StateCorruptError, match="not valid JSON"):
        StateStore(path).update(lambda state: state)
    assert path.read_text() == "{broken"


def test_state_store_rejects_symlinked_state_directory(tmp_path: Path) -> None:
    outside = tmp_path / "external"
    outside.mkdir()
    internal = tmp_path / "internal"
    internal.mkdir()
    (internal / "state").symlink_to(outside, target_is_directory=True)
    store = StateStore(internal / "state" / "state.json")
    with pytest.raises(StateStoreError, match="safely open state directory|state lock operation"):
        store.load()
    assert list(outside.iterdir()) == []


def test_state_store_detects_directory_symlink_swap_after_construction(tmp_path: Path) -> None:
    internal = tmp_path / "internal"
    state_directory = internal / "state"
    state_directory.mkdir(parents=True)
    outside = tmp_path / "external"
    outside.mkdir()
    store = StateStore(state_directory / "state.json")

    parked = internal / "state-real"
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

    path = tmp_path / "state.json"
    store = StateStore(path)
    store.save(PersistentState(), expected_revision=None)
    original = path.read_bytes()
    monkeypatch.setattr(state_store_module, "MAX_STATE_BYTES", len(original))

    with pytest.raises(StateStoreError, match="encoded state would exceed"):
        store.update(
            lambda state: replace(
                state,
                last_storage_alert_at=datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc),
            )
        )

    assert path.read_bytes() == original
    assert store.load().revision == 1


def test_state_store_reports_persisted_state_without_substituting_defaults(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path)
    assert store.has_persisted_state() is False
    store.save(PersistentState(), expected_revision=None)
    assert store.has_persisted_state() is True


def test_state_store_save_preserves_last_fallback_warning(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    original = PersistentState(last_fallback_warning="non-target slot B needs attention")
    saved = store.save(original, expected_revision=None)
    assert saved.last_fallback_warning == original.last_fallback_warning
    assert store.load().last_fallback_warning == original.last_fallback_warning


def test_update_preserves_fallback_warning_by_default_and_explicitly_clears(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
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

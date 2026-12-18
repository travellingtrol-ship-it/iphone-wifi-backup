from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from iphone_backup.retry import RetryState, RetryStateError, RetryStateStore


def test_retry_backoff_grows_exponentially_and_is_capped(tmp_path: Path) -> None:
    store = RetryStateStore(
        tmp_path / "state" / "retry-state.json",
        base_delay=timedelta(minutes=15),
        maximum_delay=timedelta(hours=1),
        jitter=lambda: 1.0,
    )
    now = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)

    first = store.record_failure(now, "device writer exited 1", failure_class="backup-tool")
    second = store.record_failure(now + timedelta(minutes=16), "device writer exited 1", failure_class="backup-tool")
    third = store.record_failure(now + timedelta(minutes=47), "verification failed", failure_class="verification")
    fourth = store.record_failure(now + timedelta(hours=2), "verification failed", failure_class="verification")

    assert first.next_retry_at == now + timedelta(minutes=15)
    assert second.next_retry_at == now + timedelta(minutes=30)
    assert third.next_retry_at == now + timedelta(minutes=107)
    assert fourth.next_retry_at == now + timedelta(hours=3)
    assert fourth.attempts == 4
    assert fourth.failure_class == "verification"


def test_retry_state_is_durable_and_clearable(tmp_path: Path) -> None:
    store = RetryStateStore(tmp_path / "state" / "retry-state.json", jitter=lambda: 1.0)
    now = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    expected = store.record_failure(now, "failed", failure_class="backup-tool")
    assert store.load() == expected
    assert not store.is_due(now)
    assert store.is_due(expected.next_retry_at)
    store.clear()
    assert store.load() == RetryState()
    assert store.is_due(now)


def test_retry_state_rejects_symlink(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (state / "retry-state.json").symlink_to(outside)
    store = RetryStateStore(state / "retry-state.json")
    with pytest.raises(RetryStateError, match="single-link regular file"):
        store.load()


def test_retry_state_rejects_invalid_jitter(tmp_path: Path) -> None:
    store = RetryStateStore(tmp_path / "state" / "retry-state.json", jitter=lambda: 2.0)
    with pytest.raises(RetryStateError, match="jitter factor"):
        store.record_failure(
            datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc),
            "failed",
            failure_class="backup-tool",
        )

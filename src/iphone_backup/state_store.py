"""Crash-conscious, process-serialized persistence for backup state.

All state mutations go through an advisory lock and atomic durable replacement.
Callers must still treat a failed save as an unknown outcome and reconcile on
restart; filesystem and device operations are not made transactional by JSON.
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from .durability import DurabilityError, atomic_write_json, ensure_directory_path_nofollow, open_directory_nofollow
from .models import PersistentState


MAX_STATE_BYTES = 1024 * 1024


class StateStoreError(RuntimeError):
    """State cannot safely be read or written."""


class StateConflictError(StateStoreError):
    """Another process changed the state since the caller read it."""


class StateCorruptError(StateStoreError):
    """Persisted state is malformed or unsafe to read."""


class StateStore:
    """Versioned JSON state store protected by flock and durable replacement."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _lock(self, exclusive: bool) -> Iterator[None]:
        parent_fd = -1
        fd = -1
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            parent_fd = ensure_directory_path_nofollow(self.path.parent)
            fd = os.open(self.lock_path.name, flags, 0o600, dir_fd=parent_fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StateStoreError("state lock must be a single-link regular file")
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        except StateStoreError:
            raise
        except (OSError, DurabilityError) as exc:
            raise StateStoreError(f"state lock operation failed: {exc}") from exc
        finally:
            if fd >= 0:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            if parent_fd >= 0:
                os.close(parent_fd)

    def _read_unlocked(self) -> PersistentState | None:
        try:
            parent_fd = open_directory_nofollow(self.path.parent)
        except (OSError, DurabilityError) as exc:
            raise StateStoreError(f"cannot safely open state directory: {exc}") from exc
        try:
            try:
                info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise StateStoreError(f"cannot inspect state file: {exc}") from exc
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StateCorruptError("state path must be a single-link regular file")
            if info.st_size > MAX_STATE_BYTES:
                raise StateCorruptError("state file exceeds the maximum permitted size")
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(self.path.name, flags, dir_fd=parent_fd)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise StateCorruptError("state file changed while opening")
                    raw = stream.read(MAX_STATE_BYTES + 1)
            except StateCorruptError:
                raise
            except OSError as exc:
                raise StateStoreError(f"cannot read state file: {exc}") from exc
        finally:
            os.close(parent_fd)
        if len(raw) > MAX_STATE_BYTES:
            raise StateCorruptError("state file exceeds the maximum permitted size")
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateCorruptError(f"state file is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise StateCorruptError("state document must be a JSON object")
        try:
            return PersistentState.from_dict(data)
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
            raise StateCorruptError(f"state document violates its schema: {exc}") from exc

    def has_persisted_state(self) -> bool:
        """Return whether a validly located state file exists, without inventing defaults."""
        with self._lock(exclusive=False):
            try:
                parent_fd = open_directory_nofollow(self.path.parent)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(f"cannot safely inspect state directory: {exc}") from exc
            try:
                try:
                    info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                except OSError as exc:
                    raise StateStoreError(f"cannot inspect state file: {exc}") from exc
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StateCorruptError("state path must be a single-link regular file")
                return True
            finally:
                os.close(parent_fd)

    def _check_encoded_size(self, state: PersistentState) -> None:
        payload = (json.dumps(state.to_dict(), sort_keys=True, separators=(",", ":")) + "\n").encode()
        if len(payload) > MAX_STATE_BYTES:
            raise StateStoreError(
                f"encoded state would exceed the maximum permitted size ({MAX_STATE_BYTES} bytes)"
            )

    def load(self) -> PersistentState:
        """Load state, returning an in-memory initial state when no file exists."""
        with self._lock(exclusive=False):
            return self._read_unlocked() or PersistentState()

    def save(self, state: PersistentState, *, expected_revision: int | None) -> PersistentState:
        """Compare-and-swap state revision and durably persist the next revision.

        expected_revision=None is valid only when the state file does not exist.
        """
        if not isinstance(state, PersistentState):
            raise TypeError("state must be a PersistentState")
        with self._lock(exclusive=True):
            current = self._read_unlocked()
            actual = current.revision if current is not None else None
            if actual != expected_revision:
                raise StateConflictError(
                    f"state revision changed: expected {expected_revision!r}, found {actual!r}"
                )
            next_revision = 1 if current is None else current.revision + 1
            updated = PersistentState(
                revision=next_revision,
                scheduler=state.scheduler,
                transaction=state.transaction,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
            )
            self._check_encoded_size(updated)
            try:
                atomic_write_json(self.path, updated.to_dict(), mode=0o600)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(f"durable state write failed: {exc}") from exc
            return updated

    def update(self, transform: Callable[[PersistentState], PersistentState]) -> PersistentState:
        """Apply one read/modify/write operation while holding the exclusive lock."""
        with self._lock(exclusive=True):
            current = self._read_unlocked() or PersistentState()
            proposed = transform(current)
            if not isinstance(proposed, PersistentState):
                raise TypeError("state transform must return PersistentState")
            updated = PersistentState(
                revision=current.revision + 1,
                scheduler=proposed.scheduler,
                transaction=proposed.transaction,
                last_storage_alert_at=proposed.last_storage_alert_at,
                last_full_backup_alert_at=proposed.last_full_backup_alert_at,
                pending_settings_audit=proposed.pending_settings_audit,
            )
            self._check_encoded_size(updated)
            try:
                atomic_write_json(self.path, updated.to_dict(), mode=0o600)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(f"durable state write failed: {exc}") from exc
            return updated

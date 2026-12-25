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
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4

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

    def archive_legacy_state(self) -> dict:
        """Validate and durably archive the legacy schema-1 scheduler journal.

        The old runner used a separate process lock, so the caller must first
        obtain explicit confirmation that the legacy service has stopped.
        This method never overwrites the legacy file: it renames it alongside
        the new journal and syncs the containing directory.
        """
        with self._lock(exclusive=True):
            try:
                parent_fd = open_directory_nofollow(self.path.parent)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(f"cannot safely open legacy state directory: {exc}") from exc
            try:
                try:
                    info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError as exc:
                    raise StateStoreError("legacy state file does not exist") from exc
                except OSError as exc:
                    raise StateStoreError(f"cannot inspect legacy state file: {exc}") from exc
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StateCorruptError("legacy state path must be a single-link regular file")
                if info.st_size > MAX_STATE_BYTES:
                    raise StateCorruptError("legacy state file exceeds the maximum permitted size")
                flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
                try:
                    fd = os.open(self.path.name, flags, dir_fd=parent_fd)
                    with os.fdopen(fd, "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise StateCorruptError("legacy state file changed while opening")
                        raw = stream.read(MAX_STATE_BYTES + 1)
                except StateCorruptError:
                    raise
                except OSError as exc:
                    raise StateStoreError(f"cannot read legacy state file: {exc}") from exc
                if len(raw) > MAX_STATE_BYTES:
                    raise StateCorruptError("legacy state file exceeds the maximum permitted size")
                try:
                    data = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise StateCorruptError(f"legacy state file is not valid JSON: {exc}") from exc
                expected = {"schema", "last_success", "last_slot", "last_full_A", "last_full_B"}
                if (
                    not isinstance(data, dict)
                    or set(data) != expected
                    or type(data.get("schema")) is not int
                    or data["schema"] != 1
                    or data.get("last_slot") not in {"A", "B"}
                ):
                    raise StateCorruptError("state file is not the recognized legacy schema-1 journal")

                def parse_timestamp(value: object, field: str, *, optional: bool = False) -> datetime | None:
                    if value is None and optional:
                        return None
                    if not isinstance(value, str):
                        raise StateCorruptError(f"legacy state field {field} must be a timestamp string")
                    try:
                        parsed = datetime.fromisoformat(value)
                    except ValueError as exc:
                        raise StateCorruptError(f"legacy state field {field} is not a valid timestamp") from exc
                    if parsed.tzinfo is None or parsed.utcoffset() is None:
                        raise StateCorruptError(f"legacy state field {field} must include a timezone")
                    return parsed

                last_success = parse_timestamp(data["last_success"], "last_success")
                last_full_a = parse_timestamp(data["last_full_A"], "last_full_A", optional=True)
                last_full_b = parse_timestamp(data["last_full_B"], "last_full_B", optional=True)
                assert last_success is not None
                if (last_full_a is not None and last_full_a > last_success) or (
                    last_full_b is not None and last_full_b > last_success
                ):
                    raise StateCorruptError("legacy full-backup timestamp is later than last_success")

                archive_name = f"{self.path.name}.legacy.{uuid4().hex}"
                try:
                    os.rename(
                        self.path.name, archive_name,
                        src_dir_fd=parent_fd, dst_dir_fd=parent_fd,
                    )
                    os.fsync(parent_fd)
                except OSError as exc:
                    raise StateStoreError(f"cannot durably archive legacy state file: {exc}") from exc
                return data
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
                last_fallback_warning=state.last_fallback_warning,
            )
            self._check_encoded_size(updated)
            try:
                atomic_write_json(self.path, updated.to_dict(), mode=0o600)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(f"durable state write failed: {exc}") from exc
            return updated

    def update(
        self,
        transform: Callable[[PersistentState], PersistentState],
        *,
        clear_fallback_warning: bool = False,
    ) -> PersistentState:
        """Apply one read/modify/write operation while holding the exclusive lock.

        clear_fallback_warning=False (default): a transform returning
        last_fallback_warning=None KEEPS the current warning, so a transform
        that rebuilds PersistentState and forgets the field cannot silently
        drop the warning.
        clear_fallback_warning=True: explicit clear; the transform's None
        clears the warning."""
        with self._lock(exclusive=True):
            current = self._read_unlocked() or PersistentState()
            proposed = transform(current)
            if not isinstance(proposed, PersistentState):
                raise TypeError("state transform must return PersistentState")
            if clear_fallback_warning:
                fallback_warning = proposed.last_fallback_warning
            elif proposed.last_fallback_warning is not None:
                fallback_warning = proposed.last_fallback_warning
            else:
                fallback_warning = current.last_fallback_warning
            updated = PersistentState(
                revision=current.revision + 1,
                scheduler=proposed.scheduler,
                transaction=proposed.transaction,
                last_storage_alert_at=proposed.last_storage_alert_at,
                last_full_backup_alert_at=proposed.last_full_backup_alert_at,
                pending_settings_audit=proposed.pending_settings_audit,
                last_fallback_warning=fallback_warning,
            )
            self._check_encoded_size(updated)
            try:
                atomic_write_json(self.path, updated.to_dict(), mode=0o600)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(f"durable state write failed: {exc}") from exc
            return updated

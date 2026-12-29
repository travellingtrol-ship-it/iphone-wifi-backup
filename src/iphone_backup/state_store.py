"""Isolated, crash-conscious persistence for coordinator and A/B slot state.

PersistentState remains the in-memory view used by the runner and transaction
manager. Its fields are stored according to ownership:

* Coordinator/coordinator.json: the exact scheduler allowlist.
* Coordinator/status.json: last-slot and failure-reason status.
* Coordinator/prewarnings.json: full-backup prewarning stages.
* Coordinator/full-a-schedule.json: the Full A schedule anchor.
* Coordinator/alerts.json: global alert bookkeeping.
* A/State/journal.json and B/State/journal.json: slot-owned transaction and
  pending settings-audit records.

All file replacements are atomic and durable. The coordinator run.lock is
the single cross-slot persistence lock.
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from .durability import (
    DurabilityError,
    atomic_write_json,
    ensure_directory_path_nofollow,
    open_directory_nofollow,
)
from .locking import LockBusyError
from .models import (
    AlertRecord,
    JournalRecord,
    ModelError,
    PersistentState,
    SchedulerState,
    Slot,
)
from .retry_policy import (
    attempt_deadline_for_config,
    retry_backoff_for_config,
)


MAX_STATE_BYTES = 1024 * 1024
MAX_COORDINATOR_FILE_BYTES = 256 * 1024

COORDINATOR_KEYS = {
    "pending_slot",
    "attempt_started_at",
    "attempt_deadline_at",
    "attempt_count",
    "next_attempt_at",
    "retry_backoff_seconds",
    "deadline_warned_at",
    "bootstrap_completed_at",
    "last_success_at",
    "last_full_a_at",
    "last_full_b_at",
}

STATUS_KEYS = {"last_slot", "last_attempt_failure_reason", "revision"}
PREWARNING_KEYS = {"full_prewarned_stages", "revision"}
FULL_A_SCHEDULE_KEYS = {"full_a_anchor_at", "revision"}
ALERT_KEYS = {
    "last_storage_alert_at",
    "last_full_backup_alert_at",
    "last_fallback_warning",
}


class StateStoreError(RuntimeError):
    """State cannot safely be read or written."""


class StateConflictError(StateStoreError):
    """Another process changed the state since the caller read it."""


class StateCorruptError(StateStoreError):
    """Persisted state is malformed or unsafe to read."""


class StateStore:
    """Combined state view over isolated coordinator and slot-owned records."""

    _thread_lock_guard = threading.Lock()
    _thread_locks: dict[str, threading.RLock] = {}
    _thread_local = threading.local()

    def __init__(self, config, lock=None):
        self.config = config
        self.coordinator_directory = Path(config.coordinator_directory)
        self.coordinator_path = Path(config.coordinator_state_path)
        self.lock_path = Path(config.coordinator_lock_path)
        self.slot_state_directories = {
            Slot.A: Path(config.slot_a_state_directory),
            Slot.B: Path(config.slot_b_state_directory),
        }
        self.status_path = self.coordinator_directory / "status.json"
        self.prewarnings_path = self.coordinator_directory / "prewarnings.json"
        self.full_a_schedule_path = self.coordinator_directory / "full-a-schedule.json"
        self.alerts_path = self.coordinator_directory / "alerts.json"
        self.revision_path = self.coordinator_directory / "revision.json"

        # When supplied, this is the one ExclusiveRunLock instance shared with
        # BackupRunner. The runner must acquire it through StateStore.exclusive()
        # so nested store operations use this same re-entrant context.
        self._shared_lock = lock


    def _ensure_state_directories(self) -> None:
        """Create Coordinator and both slot State directories safely on first use."""
        for directory in (
            self.coordinator_directory,
            self.slot_state_directories[Slot.A],
            self.slot_state_directories[Slot.B],
        ):
            directory_fd = -1
            try:
                directory_fd = ensure_directory_path_nofollow(directory)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(
                    f"cannot safely create state directory {directory}: {exc}"
                ) from exc
            finally:
                if directory_fd >= 0:
                    os.close(directory_fd)

    @classmethod
    def _lock_for_thread(cls, key: str) -> threading.RLock:
        with cls._thread_lock_guard:
            lock = cls._thread_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                cls._thread_locks[key] = lock
            return lock

    @contextmanager
    def _lock(self, exclusive: bool) -> Iterator[None]:
        """Acquire the coordinator lock; busy reads use an unlocked atomic snapshot."""
        key = str(self.lock_path)
        thread_lock = self._lock_for_thread(key)
        if not thread_lock.acquire(blocking=exclusive):
            yield
            return

        try:
            depths = getattr(self._thread_local, "depths", None)
            if depths is None:
                depths = {}
                self._thread_local.depths = depths

            depth = depths.get(key, 0)
            if depth:
                depths[key] = depth + 1
                try:
                    yield
                finally:
                    remaining = depths[key] - 1
                    if remaining:
                        depths[key] = remaining
                    else:
                        depths.pop(key, None)
                return

            if self._shared_lock is not None:
                try:
                    self._shared_lock.acquire()
                except LockBusyError:
                    if not exclusive:
                        yield
                        return
                    raise
                except Exception as exc:
                    raise StateStoreError(
                        f"cannot acquire shared coordinator lock: {exc}"
                    ) from exc

                depths[key] = 1
                try:
                    yield
                finally:
                    depths.pop(key, None)
                    self._shared_lock.release()
                return

            parent_fd = -1
            fd = -1
            flags = (
                os.O_CREAT
                | os.O_RDWR
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                parent_fd = ensure_directory_path_nofollow(self.lock_path.parent)
                fd = os.open(self.lock_path.name, flags, 0o600, dir_fd=parent_fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StateCorruptError(
                        "coordinator run.lock must be a single-link regular file"
                    )
                lock_flags = fcntl.LOCK_EX if exclusive else (fcntl.LOCK_SH | fcntl.LOCK_NB)
                try:
                    fcntl.flock(fd, lock_flags)
                except BlockingIOError:
                    if exclusive:
                        raise
                    os.close(fd)
                    fd = -1
                    os.close(parent_fd)
                    parent_fd = -1
                    yield
                    return
                depths[key] = 1
                yield
            except StateStoreError:
                raise
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(
                    f"coordinator lock operation failed: {exc}"
                ) from exc
            finally:
                depths.pop(key, None)
                if fd >= 0:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
                if parent_fd >= 0:
                    os.close(parent_fd)
        finally:
            thread_lock.release()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the global coordinator lock across a complete runner operation.

        Use this for runner-level lock boundaries when a shared ExclusiveRunLock
        was supplied. Nested load/save/update calls re-enter without another
        flock or another acquire on the underlying lock object.
        """
        with self._lock(exclusive=True):
            yield

    @staticmethod
    def _iso(value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _parse_datetime(data: dict, key: str) -> datetime | None:
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise StateCorruptError(
                f"{key} must be an ISO-8601 string or null"
            )
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise StateCorruptError(
                f"{key} is not a valid ISO-8601 timestamp"
            ) from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise StateCorruptError(f"{key} must include a timezone")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _read_json(
        path: Path,
        *,
        limit: int = MAX_COORDINATOR_FILE_BYTES,
    ) -> dict | None:
        try:
            parent_fd = open_directory_nofollow(path.parent)
        except FileNotFoundError:
            return None
        except (OSError, DurabilityError) as exc:
            raise StateStoreError(
                f"cannot safely open state directory {path.parent}: {exc}"
            ) from exc

        try:
            try:
                info = os.stat(
                    path.name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise StateStoreError(
                    f"cannot inspect state file {path}: {exc}"
                ) from exc

            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StateCorruptError(
                    f"{path} must be a single-link regular file"
                )
            if info.st_size > limit:
                raise StateCorruptError(
                    f"{path} exceeds its maximum permitted size"
                )

            flags = (
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                fd = os.open(path.name, flags, dir_fd=parent_fd)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (
                        info.st_dev,
                        info.st_ino,
                    ):
                        raise StateCorruptError(f"{path} changed while opening")
                    raw = stream.read(limit + 1)
            except StateCorruptError:
                raise
            except OSError as exc:
                raise StateStoreError(
                    f"cannot read state file {path}: {exc}"
                ) from exc
        finally:
            os.close(parent_fd)

        if len(raw) > limit:
            raise StateCorruptError(
                f"{path} exceeds its maximum permitted size"
            )
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateCorruptError(
                f"{path} is not valid JSON: {exc}"
            ) from exc
        if not isinstance(value, dict):
            raise StateCorruptError(f"{path} must contain a JSON object")
        return value

    @staticmethod
    def _validate_keys(data: dict, expected: set[str], label: str) -> None:
        if set(data) != expected:
            missing = sorted(expected - set(data))
            extra = sorted(set(data) - expected)
            raise StateCorruptError(
                f"{label} has an invalid key set "
                f"(missing={missing}, extra={extra})"
            )

    def _read_coordinator(self) -> dict:
        data = self._read_json(self.coordinator_path)
        if data is None:
            return {
                "pending_slot": None,
                "attempt_started_at": None,
                "attempt_deadline_at": None,
                "attempt_count": 0,
                "next_attempt_at": None,
                "retry_backoff_seconds": None,
                "deadline_warned_at": None,
                "bootstrap_completed_at": None,
                "last_success_at": None,
                "last_full_a_at": None,
                "last_full_b_at": None,
            }

        self._validate_keys(data, COORDINATOR_KEYS, "coordinator.json")
        pending = data["pending_slot"]
        if pending is not None and pending not in {"A", "B"}:
            raise StateCorruptError(
                "coordinator pending_slot must be A, B or null"
            )

        count = data["attempt_count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise StateCorruptError(
                "coordinator attempt_count must be a non-negative integer"
            )

        backoff = data["retry_backoff_seconds"]
        if backoff is not None and (
            isinstance(backoff, bool)
            or not isinstance(backoff, int)
            or backoff <= 0
        ):
            raise StateCorruptError(
                "coordinator retry_backoff_seconds is invalid"
            )

        for key in (
            "attempt_started_at",
            "attempt_deadline_at",
            "next_attempt_at",
            "deadline_warned_at",
            "bootstrap_completed_at",
            "last_success_at",
            "last_full_a_at",
            "last_full_b_at",
        ):
            self._parse_datetime(data, key)
        return data

    def _read_status(self) -> dict:
        data = self._read_json(self.status_path)
        if data is None:
            return {
                "last_slot": "B",
                "last_attempt_failure_reason": None,
                "revision": 0,
            }
        self._validate_keys(data, STATUS_KEYS, "status.json")
        if data["last_slot"] not in {"A", "B"}:
            raise StateCorruptError("status last_slot must be A or B")
        reason = data["last_attempt_failure_reason"]
        if reason is not None and not isinstance(reason, str):
            raise StateCorruptError(
                "status last_attempt_failure_reason must be text or null"
            )
        return data

    def _read_prewarnings(self) -> dict:
        data = self._read_json(self.prewarnings_path)
        if data is None:
            return {"full_prewarned_stages": [], "revision": 0}
        self._validate_keys(data, PREWARNING_KEYS, "prewarnings.json")
        stages = data["full_prewarned_stages"]
        if not isinstance(stages, list) or any(
            stage not in {"6h", "3h", "15m"} for stage in stages
        ):
            raise StateCorruptError(
                "prewarnings full_prewarned_stages is invalid"
            )
        return data

    def _read_full_a_schedule(self) -> dict:
        data = self._read_json(self.full_a_schedule_path)
        if data is None:
            return {"full_a_anchor_at": None, "revision": 0}
        self._validate_keys(
            data,
            FULL_A_SCHEDULE_KEYS,
            "full-a-schedule.json",
        )
        self._parse_datetime(data, "full_a_anchor_at")
        return data

    def _read_alerts(self) -> dict:
        data = self._read_json(self.alerts_path)
        if data is None:
            return {
                "last_storage_alert_at": None,
                "last_full_backup_alert_at": None,
                "last_fallback_warning": None,
            }
        self._validate_keys(data, ALERT_KEYS, "alerts.json")
        self._parse_datetime(data, "last_storage_alert_at")
        self._parse_datetime(data, "last_full_backup_alert_at")
        if data["last_fallback_warning"] is not None and not isinstance(
            data["last_fallback_warning"], str
        ):
            raise StateCorruptError(
                "alerts last_fallback_warning must be text or null"
            )
        return data

    def _read_slot_journal(self, slot: Slot) -> JournalRecord:
        path = self.slot_state_directories[slot] / "journal.json"
        data = self._read_json(path, limit=MAX_STATE_BYTES)
        if data is None:
            return JournalRecord()
        try:
            return JournalRecord.from_dict(data)
        except (
            ModelError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
        ) as exc:
            raise StateCorruptError(
                f"{slot.value} slot journal violates its schema: {exc}"
            ) from exc

    def _read_journals(self) -> tuple[Slot | None, JournalRecord]:
        journals = {
            slot: self._read_slot_journal(slot)
            for slot in (Slot.A, Slot.B)
        }
        populated = [
            slot
            for slot, journal in journals.items()
            if journal.transaction is not None
            or journal.pending_settings_audit is not None
        ]
        if len(populated) > 1:
            raise StateCorruptError(
                "both slot journals contain active state; "
                "refusing cross-slot recovery"
            )
        if not populated:
            return None, JournalRecord()
        owner = populated[0]
        return owner, journals[owner]

    def _compose(self) -> PersistentState:
        coordinator = self._read_coordinator()
        status = self._read_status()
        prewarnings = self._read_prewarnings()
        full_a_schedule = self._read_full_a_schedule()
        alerts = self._read_alerts()
        revision, coordinator_digest = self._read_revision_record()
        if any(
            record["revision"] != revision
            for record in (status, prewarnings, full_a_schedule)
        ):
            raise StateCorruptError(
                "coordinator state is inconsistent; partial write detected"
            )
        if coordinator_digest is not None:
            if self._coordinator_digest(coordinator) != coordinator_digest:
                raise StateCorruptError(
                    "coordinator state is inconsistent; partial write detected"
                )
        _, journal = self._read_journals()

        pending = coordinator["pending_slot"]
        scheduler = SchedulerState(
            last_success_at=self._parse_datetime(
                coordinator,
                "last_success_at",
            ),
            last_full_a_at=self._parse_datetime(
                coordinator,
                "last_full_a_at",
            ),
            last_full_b_at=self._parse_datetime(
                coordinator,
                "last_full_b_at",
            ),
            last_slot=Slot(status["last_slot"]),
            pending_slot=Slot(pending) if pending else None,
            attempt_started_at=self._parse_datetime(
                coordinator,
                "attempt_started_at",
            ),
            attempt_deadline_warned_at=self._parse_datetime(
                coordinator,
                "deadline_warned_at",
            ),
            full_prewarned_stages=tuple(
                prewarnings["full_prewarned_stages"]
            ),
            bootstrap_completed_at=self._parse_datetime(
                coordinator,
                "bootstrap_completed_at",
            ),
            last_attempt_failure_reason=status[
                "last_attempt_failure_reason"
            ],
            attempt_failure_count=coordinator["attempt_count"],
            attempt_next_retry_at=self._parse_datetime(
                coordinator,
                "next_attempt_at",
            ),
            full_a_anchor_at=self._parse_datetime(
                full_a_schedule,
                "full_a_anchor_at",
            ),
        )
        alert_record = AlertRecord.from_dict(alerts)
        return PersistentState(
            revision=revision,
            scheduler=scheduler,
            transaction=journal.transaction,
            pending_settings_audit=journal.pending_settings_audit,
            last_storage_alert_at=alert_record.last_storage_alert_at,
            last_full_backup_alert_at=alert_record.last_full_backup_alert_at,
            last_fallback_warning=alert_record.last_fallback_warning,
        )

    def _read_revision(self) -> int:
        value, _ = self._read_revision_record()
        return value

    def _read_revision_record(self) -> tuple[int, str | None]:
        data = self._read_json(self.revision_path)
        if data is None:
            return 0, None
        self._validate_keys(data, {"revision", "coordinator_sha256"}, "revision.json")
        value = data["revision"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise StateCorruptError("revision.json revision must be a non-negative integer")
        digest = data["coordinator_sha256"]
        if not isinstance(digest, str) or len(digest) != 64:
            raise StateCorruptError("revision.json coordinator_sha256 must be a 64-char hex digest")
        return value, digest

    def _coordinator_digest(self, payload: dict) -> str:
        import hashlib
        encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
        return hashlib.sha256(encoded).hexdigest()

    def _owner_for_state(
        self,
        proposed: PersistentState,
        current_owner: Slot | None,
    ) -> Slot | None:
        if proposed.transaction is not None:
            return proposed.transaction.slot
        if proposed.pending_settings_audit is not None:
            audit_path = Path(proposed.pending_settings_audit.active_path)
            for slot, backup_path in (
                (Slot.A, Path(self.config.slot_a_backup_directory)),
                (Slot.B, Path(self.config.slot_b_backup_directory)),
            ):
                try:
                    audit_path.relative_to(backup_path)
                    return slot
                except ValueError:
                    pass
        return current_owner

    def _coordinator_payloads(
        self,
        state: PersistentState,
    ) -> dict[Path, dict]:
        scheduler = state.scheduler
        coordinator = {
            "pending_slot": (
                scheduler.pending_slot.value
                if scheduler.pending_slot
                else None
            ),
            "attempt_started_at": self._iso(
                scheduler.attempt_started_at
            ),
            "attempt_deadline_at": self._iso(
                attempt_deadline_for_config(
                    scheduler.attempt_started_at,
                    self.config,
                )
            ),
            "attempt_count": scheduler.attempt_failure_count,
            "next_attempt_at": self._iso(
                scheduler.attempt_next_retry_at
            ),
            "retry_backoff_seconds": (
                retry_backoff_for_config(
                    scheduler.attempt_failure_count,
                    self.config,
                )
                if scheduler.attempt_failure_count > 0
                else None
            ),
            "deadline_warned_at": self._iso(
                scheduler.attempt_deadline_warned_at
            ),
            "bootstrap_completed_at": self._iso(
                scheduler.bootstrap_completed_at
            ),
            "last_success_at": self._iso(
                scheduler.last_success_at
            ),
            "last_full_a_at": self._iso(
                scheduler.last_full_a_at
            ),
            "last_full_b_at": self._iso(
                scheduler.last_full_b_at
            ),
        }
        status = {
            "last_slot": scheduler.last_slot.value,
            "last_attempt_failure_reason": (
                scheduler.last_attempt_failure_reason
            ),
            "revision": state.revision,
        }
        prewarnings = {
            "full_prewarned_stages": list(
                scheduler.full_prewarned_stages
            ),
            "revision": state.revision,
        }
        full_a_schedule = {
            "full_a_anchor_at": self._iso(
                scheduler.full_a_anchor_at
            ),
            "revision": state.revision,
        }
        alerts = state.alert_record.to_dict()

        payloads = {
            self.coordinator_path: coordinator,
            self.status_path: status,
            self.prewarnings_path: prewarnings,
            self.full_a_schedule_path: full_a_schedule,
            self.alerts_path: alerts,
        }
        for path, payload in payloads.items():
            if path == self.coordinator_path:
                self._validate_keys(
                    payload,
                    COORDINATOR_KEYS,
                    "coordinator payload",
                )
            elif path == self.status_path:
                self._validate_keys(
                    payload,
                    STATUS_KEYS,
                    "status payload",
                )
            elif path == self.prewarnings_path:
                self._validate_keys(
                    payload,
                    PREWARNING_KEYS,
                    "prewarnings payload",
                )
            elif path == self.full_a_schedule_path:
                self._validate_keys(
                    payload,
                    FULL_A_SCHEDULE_KEYS,
                    "Full A schedule payload",
                )
            else:
                self._validate_keys(
                    payload,
                    ALERT_KEYS,
                    "alerts payload",
                )
        return payloads

    def _write_payloads(self, payloads: dict[Path, dict]) -> None:
        self._ensure_state_directories()
        for path, payload in payloads.items():
            encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
            if len(encoded) > MAX_COORDINATOR_FILE_BYTES:
                raise StateStoreError(f"state payload for {path} exceeds {MAX_COORDINATOR_FILE_BYTES} bytes")
            try:
                atomic_write_json(path, payload, mode=0o600)
            except (OSError, DurabilityError) as exc:
                raise StateStoreError(
                    f"durable state write failed for {path}: {exc}"
                ) from exc

    def _write_journal(
        self,
        slot: Slot,
        journal: JournalRecord,
    ) -> None:
        self._ensure_state_directories()
        path = self.slot_state_directories[slot] / "journal.json"
        payload = journal.to_dict()
        encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
        if len(encoded) > MAX_STATE_BYTES:
            raise StateStoreError(
                f"{slot.value} slot journal exceeds {MAX_STATE_BYTES} bytes"
            )
        try:
            atomic_write_json(path, payload, mode=0o600)
        except (OSError, DurabilityError) as exc:
            raise StateStoreError(
                f"durable {slot.value} slot journal write failed: {exc}"
            ) from exc

    def _check_encoded_size(self, state: PersistentState) -> None:
        encoded = (
            json.dumps(
                {
                    str(path): payload
                    for path, payload in (
                        self._coordinator_payloads(state).items()
                    )
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode()
        if len(encoded) > MAX_STATE_BYTES:
            raise StateStoreError(
                f"encoded coordinator state exceeds {MAX_STATE_BYTES} bytes"
            )

    def load(self) -> PersistentState:
        """Load a combined view; never merge two simultaneously populated journals."""
        with self._lock(exclusive=False):
            return self._compose()

    def has_persisted_state(self) -> bool:
        """Return whether any owned state file currently exists."""
        with self._lock(exclusive=False):
            paths = [
                self.coordinator_path,
                self.status_path,
                self.prewarnings_path,
                self.full_a_schedule_path,
                self.alerts_path,
                self.slot_state_directories[Slot.A] / "journal.json",
                self.slot_state_directories[Slot.B] / "journal.json",
            ]
            for path in paths:
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise StateStoreError(
                        f"cannot inspect state path {path}: {exc}"
                    ) from exc
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StateCorruptError(
                        f"{path} must be a single-link regular file"
                    )
                return True
            return False

    def save(
        self,
        state: PersistentState,
        *,
        expected_revision: int | None = None,
    ) -> PersistentState:
        """Persist a combined view under the global coordinator lock.

        The in-memory revision remains an API compatibility value. Files are
        independently atomically replaced; the global lock prevents another
        cooperating writer from observing or producing an interleaved update.
        """
        if not isinstance(state, PersistentState):
            raise TypeError("state must be a PersistentState")

        with self._lock(exclusive=True):
            current = self._compose()
            persisted_revision = self._read_revision()
            if expected_revision is None:
                if persisted_revision > 0:
                    raise StateConflictError(
                        "state revision mismatch: expected revision is required once state exists"
                    )
            elif expected_revision != persisted_revision:
                raise StateConflictError(
                    f"state revision mismatch: expected {expected_revision}, found {persisted_revision}"
                )
            new_revision = persisted_revision + 1
            owner, _ = self._read_journals()
            proposed_owner = self._owner_for_state(state, owner)

            self._check_encoded_size(state)
            coordinator_payload = self._coordinator_payloads(state)[self.coordinator_path]
            payloads = self._coordinator_payloads(state)
            payloads[self.status_path]["revision"] = new_revision
            payloads[self.prewarnings_path]["revision"] = new_revision
            payloads[self.full_a_schedule_path]["revision"] = new_revision
            payloads.pop(self.coordinator_path, None)
            self._write_payloads(payloads)
            if proposed_owner is not None:
                self._write_journal(proposed_owner, JournalRecord(state.transaction, state.pending_settings_audit))
            elif owner is not None:
                self._write_journal(owner, JournalRecord())
            revision_payload = {
                "revision": new_revision,
                "coordinator_sha256": self._coordinator_digest(coordinator_payload),
            }
            self._write_payloads({self.revision_path: revision_payload})
            self._write_payloads({self.coordinator_path: coordinator_payload})
            return PersistentState(
                revision=new_revision,
                scheduler=state.scheduler,
                transaction=state.transaction,
                last_storage_alert_at=state.last_storage_alert_at,
                last_full_backup_alert_at=state.last_full_backup_alert_at,
                pending_settings_audit=state.pending_settings_audit,
                last_fallback_warning=state.last_fallback_warning,
            )

    def update(
        self,
        transform: Callable[[PersistentState], PersistentState],
        *,
        clear_fallback_warning: bool = False,
    ) -> PersistentState:
        """Apply one read/modify/write operation while holding the global lock."""
        with self._lock(exclusive=True):
            current = self._compose()
            proposed = transform(current)
            if not isinstance(proposed, PersistentState):
                raise TypeError(
                    "state transform must return PersistentState"
                )

            if clear_fallback_warning:
                fallback_warning = proposed.last_fallback_warning
            elif proposed.last_fallback_warning is not None:
                fallback_warning = proposed.last_fallback_warning
            else:
                fallback_warning = current.last_fallback_warning

            persisted_revision = self._read_revision()
            new_revision = persisted_revision + 1
            updated = PersistentState(
                revision=new_revision,
                scheduler=proposed.scheduler,
                transaction=proposed.transaction,
                last_storage_alert_at=proposed.last_storage_alert_at,
                last_full_backup_alert_at=proposed.last_full_backup_alert_at,
                pending_settings_audit=proposed.pending_settings_audit,
                last_fallback_warning=fallback_warning,
            )

            owner, _ = self._read_journals()
            proposed_owner = self._owner_for_state(updated, owner)
            self._check_encoded_size(updated)
            coordinator_payload = self._coordinator_payloads(updated)[self.coordinator_path]
            payloads = self._coordinator_payloads(updated)
            payloads[self.status_path]["revision"] = new_revision
            payloads[self.prewarnings_path]["revision"] = new_revision
            payloads[self.full_a_schedule_path]["revision"] = new_revision
            payloads.pop(self.coordinator_path, None)
            self._write_payloads(payloads)
            if proposed_owner is not None:
                self._write_journal(proposed_owner, JournalRecord(updated.transaction, updated.pending_settings_audit))
            elif owner is not None:
                self._write_journal(owner, JournalRecord())
            revision_payload = {
                "revision": new_revision,
                "coordinator_sha256": self._coordinator_digest(coordinator_payload),
            }
            self._write_payloads({self.revision_path: revision_payload})
            self._write_payloads({self.coordinator_path: coordinator_payload})
            return updated

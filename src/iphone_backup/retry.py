"""Persistent exponential backoff for repeated backup-tool and verification failures."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import SystemRandom
from typing import Callable

from .durability import DurabilityError, atomic_write_json, ensure_directory_path_nofollow


MAX_RETRY_STATE_BYTES = 16 * 1024


class RetryStateError(RuntimeError):
    """Retry state is malformed or cannot be persisted safely."""


@dataclass(frozen=True)
class RetryState:
    attempts: int = 0
    next_retry_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_error: str | None = None
    failure_class: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or self.attempts < 0:
            raise RetryStateError("retry attempt count must be a non-negative integer")
        for name in ("next_retry_at", "last_failure_at"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
            ):
                raise RetryStateError(f"{name} must be timezone-aware")
        if self.last_error is not None and not isinstance(self.last_error, str):
            raise RetryStateError("last_error must be text or null")
        if self.failure_class is not None and not isinstance(self.failure_class, str):
            raise RetryStateError("failure_class must be text or null")

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "attempts": self.attempts,
            "next_retry_at": self.next_retry_at.astimezone(timezone.utc).isoformat() if self.next_retry_at else None,
            "last_failure_at": self.last_failure_at.astimezone(timezone.utc).isoformat() if self.last_failure_at else None,
            "last_error": self.last_error,
            "failure_class": self.failure_class,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RetryState":
        expected = {"schema_version", "attempts", "next_retry_at", "last_failure_at", "last_error", "failure_class"}
        if not isinstance(data, dict) or set(data) != expected or data.get("schema_version") != 1:
            raise RetryStateError("retry state has an unsupported schema or document shape")

        def parse(value, name):
            if value is None:
                return None
            if not isinstance(value, str):
                raise RetryStateError(f"{name} is malformed")
            try:
                result = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise RetryStateError(f"{name} is malformed") from exc
            if result.tzinfo is None or result.utcoffset() is None:
                raise RetryStateError(f"{name} must include a timezone")
            return result.astimezone(timezone.utc)

        return cls(
            attempts=data["attempts"],
            next_retry_at=parse(data["next_retry_at"], "next_retry_at"),
            last_failure_at=parse(data["last_failure_at"], "last_failure_at"),
            last_error=data["last_error"],
            failure_class=data["failure_class"],
        )


class RetryStateStore:
    """Atomic internal-disk retry state, serialized by the main runner lock."""

    def __init__(
        self,
        path: Path,
        *,
        base_delay: timedelta = timedelta(minutes=15),
        maximum_delay: timedelta = timedelta(hours=6),
        jitter: Callable[[], float] | None = None,
    ):
        self.path = Path(path)
        self.base_delay = base_delay
        self.maximum_delay = maximum_delay
        self.jitter = jitter or (lambda: SystemRandom().uniform(0.9, 1.1))

    def load(self) -> RetryState:
        try:
            parent_fd = ensure_directory_path_nofollow(self.path.parent)
        except (OSError, DurabilityError) as exc:
            raise RetryStateError("cannot safely open retry-state directory") from exc
        try:
            try:
                info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return RetryState()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_RETRY_STATE_BYTES:
                raise RetryStateError("retry state must be a bounded single-link regular file")
            fd = os.open(
                self.path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise RetryStateError("retry state changed while opening")
                raw = stream.read(MAX_RETRY_STATE_BYTES + 1)
            if len(raw) > MAX_RETRY_STATE_BYTES:
                raise RetryStateError("retry state exceeds its size limit")
        except RetryStateError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RetryStateError("cannot safely read retry state") from exc
        finally:
            os.close(parent_fd)
        try:
            return RetryState.from_dict(json.loads(raw))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RetryStateError("retry state is not valid JSON") from exc

    def save(self, state: RetryState) -> None:
        try:
            atomic_write_json(self.path, state.to_dict(), mode=0o600)
        except (OSError, DurabilityError) as exc:
            raise RetryStateError("cannot durably write retry state") from exc

    def record_failure(
        self,
        now: datetime,
        error: str,
        *,
        failure_class: str,
    ) -> RetryState:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("failure time must be timezone-aware")
        current = self.load()
        attempts = current.attempts + 1
        delay_seconds = min(
            self.base_delay.total_seconds() * (2 ** min(attempts - 1, 20)),
            self.maximum_delay.total_seconds(),
        )
        factor = self.jitter()
        if not 0.5 <= factor <= 1.5:
            raise RetryStateError("retry jitter factor is outside the safe range")
        delay = timedelta(seconds=delay_seconds * factor)
        updated = RetryState(
            attempts=attempts,
            next_retry_at=now.astimezone(timezone.utc) + delay,
            last_failure_at=now.astimezone(timezone.utc),
            last_error=error[:1000],
            failure_class=failure_class,
        )
        self.save(updated)
        return updated

    def clear(self) -> None:
        try:
            parent_fd = ensure_directory_path_nofollow(self.path.parent)
        except (OSError, DurabilityError) as exc:
            raise RetryStateError("cannot safely open retry-state directory for removal") from exc
        try:
            try:
                info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.fsync(parent_fd)
                return
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RetryStateError("refusing to remove unsafe retry state")
            os.unlink(self.path.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except RetryStateError:
            raise
        except OSError as exc:
            raise RetryStateError("cannot durably clear retry state") from exc
        finally:
            os.close(parent_fd)

    def is_due(self, now: datetime) -> bool:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("current time must be timezone-aware")
        state = self.load()
        return state.next_retry_at is None or now.astimezone(timezone.utc) >= state.next_retry_at

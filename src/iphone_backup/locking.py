"""Single exclusive process lock shared by backup, recovery and maintenance."""
from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path

from .durability import DurabilityError, open_directory_nofollow


class LockError(RuntimeError):
    """The runner lock could not be acquired or validated."""


class LockBusyError(LockError):
    """Another runner process currently owns the exclusive lock."""


class ExclusiveRunLock:
    """Non-blocking advisory lock; hold for the entire mutating operation."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            raise LockError("lock object is already acquired")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        parent_fd = -1
        fd = -1
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            parent_fd = open_directory_nofollow(self.path.parent)
            fd = os.open(self.path.name, flags, 0o600, dir_fd=parent_fd)
        except (OSError, DurabilityError) as exc:
            if fd >= 0:
                os.close(fd)
            raise LockError(f"cannot safely open runner lock: {exc}") from exc
        finally:
            if parent_fd >= 0:
                os.close(parent_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise LockError("runner lock must be a single-link regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockBusyError("another backup operation holds the runner lock") from exc
            self._fd = fd
        except BaseException:
            os.close(fd)
            raise

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "ExclusiveRunLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()

"""Single exclusive process lock shared by backup, recovery and maintenance."""
from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path

from .durability import DurabilityError, ensure_directory_path_nofollow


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
        parent_fd = -1
        fd = -1
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            parent_fd = ensure_directory_path_nofollow(self.path.parent)
            fd = os.open(self.path.name, flags, 0o600, dir_fd=parent_fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise LockError("runner lock must be a single-link regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockBusyError("another backup operation holds the runner lock") from exc
            # Detect unlink/recreate races during acquisition: the pathname must
            # still identify the exact inode whose advisory lock we now hold.
            named = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
            opened = os.fstat(fd)
            if (
                not stat.S_ISREG(named.st_mode)
                or named.st_nlink != 1
                or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise LockError("runner lock path changed while acquiring the lock")
            self._fd = fd
            fd = -1
        except (OSError, DurabilityError) as exc:
            raise LockError(f"cannot open runner lock safely: {exc}") from exc
        finally:
            if fd >= 0:
                os.close(fd)
            if parent_fd >= 0:
                os.close(parent_fd)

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

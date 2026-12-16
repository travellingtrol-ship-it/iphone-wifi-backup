"""Linux filesystem durability primitives for the clean iPhone backup rebuild.

These primitives deliberately fail closed. They do not by themselves implement
the transaction protocol or prove SSD firmware/power-loss behaviour.
"""
from __future__ import annotations

import ctypes
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


class DurabilityError(RuntimeError):
    """A required filesystem durability or inventory operation failed."""


def fsync_directory(path: Path) -> None:
    """Flush directory entries for *path* and fail if the operation fails."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    except OSError as exc:
        raise DurabilityError(f"fsync directory failed: {path}: {exc}") from exc
    finally:
        os.close(fd)


def atomic_write_json(path: Path, value: dict[str, Any], *, mode: int = 0o600) -> None:
    """Atomically replace a JSON state file and durably flush file + parent."""
    path = Path(path)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    temp_path = Path(temporary)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        fsync_directory(parent)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _lstat(path: Path) -> os.stat_result:
    try:
        return path.lstat()
    except OSError as exc:
        raise DurabilityError(f"cannot inspect candidate path {path}: {exc}") from exc


def fsync_tree(root: Path) -> int:
    """Inventory and fsync a tree without following symlinks.

    Only regular files and directories are accepted. Symlinks, sockets, devices,
    FIFOs and other special files fail closed. Returns the regular-file count.
    """
    root = Path(root)
    root_stat = _lstat(root)
    if not stat.S_ISDIR(root_stat.st_mode):
        raise DurabilityError(f"candidate root is not a real directory: {root}")

    files: list[Path] = []
    directories: list[Path] = [root]
    stack = [root]
    root_dev = root_stat.st_dev

    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError as exc:
            raise DurabilityError(f"cannot scan {current}: {exc}") from exc
        for entry in entries:
            child = Path(entry.path)
            info = _lstat(child)
            if info.st_dev != root_dev:
                raise DurabilityError(f"mount/device boundary inside candidate: {child}")
            if stat.S_ISDIR(info.st_mode):
                directories.append(child)
                stack.append(child)
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise DurabilityError(f"hard-linked file in candidate: {child}")
                files.append(child)
            else:
                raise DurabilityError(f"unsupported special file in candidate: {child}")

    # Flush file contents first, then directory entries from leaves to root.
    for path in files:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(path, flags)
            try:
                current = os.fstat(fd)
                if not stat.S_ISREG(current.st_mode) or current.st_dev != root_dev:
                    raise DurabilityError(f"candidate file changed during inventory: {path}")
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise DurabilityError(f"fsync file failed: {path}: {exc}") from exc

    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        fsync_directory(directory)

    # Recheck the root identity after traversal to detect replacement.
    final = _lstat(root)
    if (final.st_dev, final.st_ino) != (root_stat.st_dev, root_stat.st_ino):
        raise DurabilityError("candidate root identity changed during durability barrier")
    return len(files)


def sync_filesystem(path: Path) -> None:
    """Call Linux syncfs for the filesystem containing *path*."""
    if os.name != "posix":
        raise DurabilityError("syncfs requires a supported POSIX/Linux platform")
    libc = ctypes.CDLL(None, use_errno=True)
    syncfs_fn = getattr(libc, "syncfs", None)
    if syncfs_fn is None:
        raise DurabilityError("libc does not expose syncfs; refusing durability claim")
    syncfs_fn.argtypes = [ctypes.c_int]
    syncfs_fn.restype = ctypes.c_int
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        if syncfs_fn(fd) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(path))
    except OSError as exc:
        raise DurabilityError(f"syncfs failed for {path}: {exc}") from exc
    finally:
        os.close(fd)


def durable_candidate(root: Path, *, filesystem_type: str) -> dict[str, int | str]:
    """Apply file/directory fsync followed by syncfs; return recorded evidence.
    
    filesystem_type must come from the validated mount identity, not caller guesswork.
    """
    root = Path(root)
    count = fsync_tree(root)
    sync_filesystem(root)
    return {
        "method": "fsync-files-and-directories+syncfs",
        "filesystem_type": filesystem_type,
        "regular_files": count,
        "completed_unix_ns": __import__("time").time_ns(),
    }

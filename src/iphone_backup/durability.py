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
    """Inventory and fsync a tree through directory file descriptors.

    Relative openat/stat operations prevent a path component from being swapped
    for a symlink between inventory and file open. Only regular files and
    directories are accepted; hardlinks and nested mount boundaries fail closed.
    """
    root = Path(root)
    try:
        root_before = root.lstat()
        if not stat.S_ISDIR(root_before.st_mode):
            raise DurabilityError(f"candidate root is not a real directory: {root}")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        root_fd = os.open(root, flags)
    except DurabilityError:
        raise
    except OSError as exc:
        raise DurabilityError(f"cannot open candidate root safely: {root}: {exc}") from exc

    root_info = os.fstat(root_fd)
    if (root_info.st_dev, root_info.st_ino) != (root_before.st_dev, root_before.st_ino):
        os.close(root_fd)
        raise DurabilityError("candidate root changed while opening")
    root_dev = root_info.st_dev
    file_count = 0

    def walk(directory_fd: int, display_path: Path) -> None:
        nonlocal file_count
        with os.scandir(directory_fd) as iterator:
            names = sorted(entry.name for entry in iterator)
        for name in names:
            child_path = display_path / name
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if info.st_dev != root_dev:
                    raise DurabilityError(f"mount/device boundary inside candidate: {child_path}")
                if stat.S_ISDIR(info.st_mode):
                    child_fd = os.open(name, flags, dir_fd=directory_fd)
                    try:
                        opened = os.fstat(child_fd)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino) or not stat.S_ISDIR(opened.st_mode):
                            raise DurabilityError(f"candidate directory changed during inventory: {child_path}")
                        walk(child_fd, child_path)
                        os.fsync(child_fd)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink != 1:
                        raise DurabilityError(f"hard-linked file in candidate: {child_path}")
                    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
                    file_fd = os.open(name, file_flags, dir_fd=directory_fd)
                    try:
                        opened = os.fstat(file_fd)
                        if (
                            not stat.S_ISREG(opened.st_mode)
                            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                            or opened.st_nlink != 1
                        ):
                            raise DurabilityError(f"candidate file changed during inventory: {child_path}")
                        os.fsync(file_fd)
                    finally:
                        os.close(file_fd)
                    file_count += 1
                else:
                    raise DurabilityError(f"unsupported special file in candidate: {child_path}")
            except DurabilityError:
                raise
            except OSError as exc:
                raise DurabilityError(f"cannot safely inventory {child_path}: {exc}") from exc
        os.fsync(directory_fd)

    try:
        walk(root_fd, root)
    except OSError as exc:
        raise DurabilityError(f"directory durability barrier failed for {root}: {exc}") from exc
    finally:
        os.close(root_fd)

    final = _lstat(root)
    if (final.st_dev, final.st_ino) != (root_info.st_dev, root_info.st_ino):
        raise DurabilityError("candidate root identity changed during durability barrier")
    return file_count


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

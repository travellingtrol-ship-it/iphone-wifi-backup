"""Linux filesystem durability primitives for the clean iPhone backup rebuild.

These primitives deliberately fail closed. They do not by themselves implement
the transaction protocol or prove SSD firmware/power-loss behaviour.
"""
from __future__ import annotations

import ctypes
import json
import os
import stat
import secrets
from pathlib import Path
from typing import Any


class DurabilityError(RuntimeError):
    """A required filesystem durability or inventory operation failed."""


def mount_id_for_fd(fd: int) -> int:
    """Read Linux's mount ID for an already-open descriptor (distinguishes bind mounts)."""
    try:
        with open(f"/proc/self/fdinfo/{fd}", "r", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("mnt_id:"):
                    return int(line.split(":", 1)[1].strip())
    except (OSError, ValueError) as exc:
        raise DurabilityError(f"cannot identify mount for open descriptor: {exc}") from exc
    raise DurabilityError("kernel did not expose a mount ID for an open descriptor")


def preflight_tree_mounts(
    root_fd: int,
    expected_mount_id: int,
    display_path: Path,
    *,
    skip_root_names: tuple[str, ...] = (),
) -> None:
    """Inspect an entire tree without mutation and reject mount crossings or unsafe entries."""
    def walk(directory_fd: int, current_path: Path, *, is_root: bool) -> None:
        with os.scandir(directory_fd) as iterator:
            names = sorted(entry.name for entry in iterator)
        for name in names:
            if is_root and name in skip_root_names:
                continue
            child_path = current_path / name
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise DurabilityError(f"symlink in protected tree: {child_path}")
                if stat.S_ISDIR(info.st_mode):
                    child_fd = os.open(
                        name,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                        dir_fd=directory_fd,
                    )
                    try:
                        opened = os.fstat(child_fd)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise DurabilityError(f"directory changed during mount preflight: {child_path}")
                        if mount_id_for_fd(child_fd) != expected_mount_id:
                            raise DurabilityError(f"nested mount boundary in protected tree: {child_path}")
                        walk(child_fd, child_path, is_root=False)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink != 1:
                        raise DurabilityError(f"hard-linked file in protected tree: {child_path}")
                    file_fd = os.open(
                        name,
                        getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                        dir_fd=directory_fd,
                    )
                    try:
                        opened = os.fstat(file_fd)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise DurabilityError(f"file changed during mount preflight: {child_path}")
                        if mount_id_for_fd(file_fd) != expected_mount_id:
                            raise DurabilityError(f"nested mount boundary in protected tree: {child_path}")
                    finally:
                        os.close(file_fd)
                else:
                    raise DurabilityError(f"unsupported special file in protected tree: {child_path}")
            except DurabilityError:
                raise
            except OSError as exc:
                raise DurabilityError(f"cannot safely preflight {child_path}: {exc}") from exc

    if mount_id_for_fd(root_fd) != expected_mount_id:
        raise DurabilityError(f"protected tree root is on an unexpected mount: {display_path}")
    walk(root_fd, display_path, is_root=True)


def open_directory_nofollow(path: Path) -> int:
    """Open an absolute directory path component-by-component without following symlinks."""
    absolute = Path(os.path.abspath(path))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open("/", flags)
    try:
        for component in absolute.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            try:
                # Repeat the parent barrier for existing components too: an earlier
                # mkdir may have succeeded even if its fsync failed.
                os.fsync(fd)
            except BaseException:
                os.close(next_fd)
                raise
            os.close(fd)
            fd = next_fd
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise DurabilityError(f"state parent is not a real directory: {absolute}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def ensure_directory_path_nofollow(path: Path, *, mode: int = 0o700) -> int:
    """Create/open every directory component relative to pinned descriptors."""
    absolute = Path(os.path.abspath(path))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open("/", flags)
    try:
        for component in absolute.parts[1:]:
            created = False
            try:
                os.mkdir(component, mode=mode, dir_fd=fd)
                created = True
            except FileExistsError:
                pass
            if created:
                # Persist the new directory entry in its parent before descending.
                os.fsync(fd)
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise DurabilityError(f"state parent is not a real directory: {absolute}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def fsync_directory(path: Path) -> None:
    """Flush directory entries through a pinned, no-follow directory descriptor."""
    try:
        fd = open_directory_nofollow(path)
    except OSError as exc:
        raise DurabilityError(f"cannot safely open directory for fsync: {path}: {exc}") from exc
    try:
        os.fsync(fd)
    except OSError as exc:
        raise DurabilityError(f"fsync directory failed: {path}: {exc}") from exc
    finally:
        os.close(fd)


def atomic_write_json(path: Path, value: dict[str, Any], *, mode: int = 0o600) -> None:
    """Atomically replace JSON using a pinned parent descriptor and durable fsyncs."""
    path = Path(os.path.abspath(path))
    parent = path.parent
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    parent_fd = ensure_directory_path_nofollow(parent)
    temporary = f".{path.name}.{secrets.token_hex(12)}.tmp"
    fd = -1
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(temporary, flags, mode, dir_fd=parent_fd)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=True) as stream:
            fd = -1
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(parent_fd)


def _lstat(path: Path) -> os.stat_result:
    try:
        return path.lstat()
    except OSError as exc:
        raise DurabilityError(f"cannot inspect candidate path {path}: {exc}") from exc


def _walk_tree(root: Path, *, sync: bool) -> int:
    """Validate a tree through pinned descriptors; optionally fsync every file and directory."""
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
    try:
        root_mount_id = mount_id_for_fd(root_fd)
    except DurabilityError:
        os.close(root_fd)
        raise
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
                        if mount_id_for_fd(child_fd) != root_mount_id:
                            raise DurabilityError(f"nested mount boundary inside candidate: {child_path}")
                        walk(child_fd, child_path)
                        if sync:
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
                        if mount_id_for_fd(file_fd) != root_mount_id:
                            raise DurabilityError(f"nested mount boundary inside candidate: {child_path}")
                        if sync:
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
        if sync:
            os.fsync(directory_fd)

    try:
        walk(root_fd, root)
    except OSError as exc:
        action = "durability barrier" if sync else "safety inventory"
        raise DurabilityError(f"{action} failed for {root}: {exc}") from exc
    finally:
        os.close(root_fd)

    final = _lstat(root)
    if (final.st_dev, final.st_ino) != (root_info.st_dev, root_info.st_ino):
        raise DurabilityError("candidate root identity changed during tree walk")
    return file_count


def validate_tree(root: Path) -> int:
    """Read-only safety inventory: reject symlinks, hardlinks, special files and mount boundaries."""
    return _walk_tree(root, sync=False)


def fsync_tree(root: Path) -> int:
    """Inventory and fsync a tree through descriptor-pinned, no-follow operations."""
    return _walk_tree(root, sync=True)


def sync_filesystem_fd(fd: int, *, label: str = "candidate") -> None:
    """Call Linux syncfs on an already-open, identity-pinned filesystem descriptor."""
    if os.name != "posix":
        raise DurabilityError("syncfs requires a supported POSIX/Linux platform")
    libc = ctypes.CDLL(None, use_errno=True)
    syncfs_fn = getattr(libc, "syncfs", None)
    if syncfs_fn is None:
        raise DurabilityError("libc does not expose syncfs; refusing durability claim")
    syncfs_fn.argtypes = [ctypes.c_int]
    syncfs_fn.restype = ctypes.c_int
    if syncfs_fn(fd) != 0:
        error = ctypes.get_errno()
        raise DurabilityError(f"syncfs failed for {label}: {OSError(error, os.strerror(error))}")


def sync_filesystem(path: Path) -> None:
    """Call Linux syncfs for the filesystem containing *path*."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise DurabilityError(f"cannot safely open filesystem path {path}: {exc}") from exc
    try:
        sync_filesystem_fd(fd, label=str(path))
    finally:
        os.close(fd)


def durable_candidate(root: Path, *, filesystem_type: str) -> dict[str, int | str]:
    """Apply file/directory fsync followed by syncfs; return recorded evidence.
    
    filesystem_type must come from the validated mount identity, not caller guesswork.
    """
    root = Path(root)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        before = root.lstat()
        root_fd = os.open(root, flags)
    except OSError as exc:
        raise DurabilityError(f"cannot pin candidate filesystem root: {root}: {exc}") from exc
    try:
        opened = os.fstat(root_fd)
        if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise DurabilityError("candidate root changed while pinning filesystem descriptor")
        count = fsync_tree(root)
        sync_filesystem_fd(root_fd, label=str(root))
        final = _lstat(root)
        if (final.st_dev, final.st_ino) != (opened.st_dev, opened.st_ino):
            raise DurabilityError("candidate root identity changed during filesystem durability barrier")
        return {
            "method": "fsync-files-and-directories+syncfs",
            "filesystem_type": filesystem_type,
            "regular_files": count,
            "completed_unix_ns": __import__("time").time_ns(),
        }
    finally:
        os.close(root_fd)

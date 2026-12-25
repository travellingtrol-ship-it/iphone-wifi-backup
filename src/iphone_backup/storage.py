"""External SSD identity, safe path handling and durable namespace operations."""
from __future__ import annotations

import ctypes
import errno
import os
import re
import stat
from pathlib import Path
from typing import Iterable

from .durability import DurabilityError, fsync_directory, mount_id_for_fd, preflight_tree_mounts


_LIBC = ctypes.CDLL(None, use_errno=True)
_RENAMEAT2 = getattr(_LIBC, "renameat2", None)
if _RENAMEAT2 is not None:
    _RENAMEAT2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    _RENAMEAT2.restype = ctypes.c_int


def _decode_mountinfo_path(value: str) -> str:
    """Decode mountinfo octal byte escapes while preserving UTF-8 path names."""
    raw = value.encode("utf-8")
    decoded = re.sub(
        rb"\\([0-7]{3})",
        lambda match: bytes((int(match.group(1), 8),)),
        raw,
    )
    return os.fsdecode(decoded)


class StorageIdentityError(RuntimeError):
    """The configured external filesystem is absent or not the expected device."""


class StorageOperationError(RuntimeError):
    """A safe filesystem operation could not be completed."""


class UnsafeBackupPathError(StorageOperationError):
    """A backup path contains a symlink or other unsafe directory component."""


class StorageGuard:
    """Require the configured mountpoint to be backed by the expected UUID."""

    def __init__(self, mountpoint: Path, filesystem_uuid: str):
        self.mountpoint = Path(mountpoint)
        self.filesystem_uuid = filesystem_uuid.lower()
        self.device_path = Path("/dev/disk/by-uuid") / filesystem_uuid
        self.supported_filesystems = {"ext4", "btrfs", "xfs"}
        self._validated_mount_id: int | None = None

    def validate(self) -> str:
        self._validated_mount_id = None
        try:
            mount_info = self.mountpoint.lstat()
            if stat.S_ISLNK(mount_info.st_mode) or not stat.S_ISDIR(mount_info.st_mode):
                raise StorageIdentityError("backup mountpoint must be a real directory")
            if not os.path.ismount(self.mountpoint):
                raise StorageIdentityError("configured backup path is not a mountpoint")
            device_info = self.device_path.stat()
            if not stat.S_ISBLK(device_info.st_mode):
                raise StorageIdentityError("configured UUID does not resolve to a block device")
        except StorageIdentityError:
            raise
        except OSError as exc:
            raise StorageIdentityError(f"cannot validate backup filesystem identity: {exc}") from exc
        expected_device = (os.major(device_info.st_rdev), os.minor(device_info.st_rdev))
        mountpoint = str(self.mountpoint.resolve())
        filesystem_type = None
        mounted_source = None
        mount_fd = -1
        opened_mount_device = None
        try:
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            mount_fd = os.open(self.mountpoint, flags)
            opened_device = os.fstat(mount_fd).st_dev
            opened_mount_device = (os.major(opened_device), os.minor(opened_device))
            visible_mount_id = mount_id_for_fd(mount_fd)
            with open("/proc/self/mountinfo", encoding="utf-8") as stream:
                for line in stream:
                    fields = line.split()
                    if len(fields) < 10 or "-" not in fields:
                        continue
                    try:
                        record_mount_id = int(fields[0])
                    except ValueError:
                        continue
                    mounted_path = _decode_mountinfo_path(fields[4])
                    # A mountpoint can have hidden overmount records. Trust
                    # only the record belonging to the mount actually opened.
                    if mounted_path == mountpoint and record_mount_id == visible_mount_id:
                        separator = fields.index("-")
                        filesystem_type = fields[separator + 1]
                        mounted_source = _decode_mountinfo_path(fields[separator + 2])
                        break
        except (OSError, DurabilityError) as exc:
            raise StorageIdentityError(f"cannot inspect visible mount filesystem type: {exc}") from exc
        finally:
            if mount_fd >= 0:
                os.close(mount_fd)
        if filesystem_type not in self.supported_filesystems:
            raise StorageIdentityError(
                f"unsupported or unidentified backup filesystem: {filesystem_type!r}"
            )
        if filesystem_type == "btrfs":
            # Btrfs may expose an anonymous st_dev rather than the backing
            # block-device major/minor. Validate the mountinfo source instead.
            try:
                source_info = Path(mounted_source or "").stat()
            except OSError as exc:
                raise StorageIdentityError(
                    f"cannot identify the mounted Btrfs source {mounted_source!r}"
                ) from exc
            if not stat.S_ISBLK(source_info.st_mode) or source_info.st_rdev != device_info.st_rdev:
                raise StorageIdentityError(
                    f"wrong Btrfs source mounted: expected {self.device_path}, found {mounted_source}"
                )
        elif opened_mount_device != expected_device:
            raise StorageIdentityError(
                f"wrong filesystem mounted: expected device {expected_device}, found {opened_mount_device}"
            )
        self._validated_mount_id = visible_mount_id
        return filesystem_type

    def validate_path_on_mount(self, path: Path) -> None:
        """Require a directory to remain beneath the exact mount validated above."""
        expected_mount_id = self._validated_mount_id
        if expected_mount_id is None:
            raise StorageIdentityError("storage mount must be validated before checking backup paths")
        fd = -1
        try:
            fd = _open_directory_beneath(self.mountpoint, Path(path))
            if mount_id_for_fd(fd) != expected_mount_id:
                raise StorageIdentityError("backup path is not on the validated SSD mount")
        except StorageIdentityError:
            raise
        except (OSError, DurabilityError, StorageOperationError) as exc:
            raise StorageIdentityError(f"backup path is missing, unsafe, or crosses a mount boundary: {exc}") from exc
        finally:
            if fd >= 0:
                os.close(fd)


def path_under_root(root: Path, path: Path, *, allow_missing: bool = True) -> Path:
    """Return a lexical absolute path beneath root, rejecting symlink components."""
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise StorageOperationError(f"path escapes backup root: {path}") from exc

    current = root
    try:
        root_info = current.lstat()
    except OSError as exc:
        raise StorageOperationError(f"cannot inspect backup root: {exc}") from exc
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise StorageOperationError("backup root must be a real directory")

    for part in relative.parts:
        if part in ("", ".", ".."):
            raise StorageOperationError("unsafe path component")
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing:
                continue
            raise StorageOperationError(f"required path does not exist: {current}")
        except OSError as exc:
            raise StorageOperationError(f"cannot inspect path {current}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise UnsafeBackupPathError(f"symlink in backup path: {current}")
    return path


def resolve_device_backup_path(backup_root: Path, slot_root: Path, device_udid: str) -> Path:
    """Resolve one safe case-insensitive device directory, preserving its on-disk spelling."""
    backup_root = Path(os.path.abspath(backup_root))
    slot_root = path_under_root(backup_root, Path(slot_root))
    try:
        info = slot_root.lstat()
    except FileNotFoundError:
        return slot_root / device_udid
    except OSError as exc:
        raise StorageOperationError(f"cannot inspect backup slot directory: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise UnsafeBackupPathError("backup slot must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise StorageOperationError("backup slot must be a real directory")
    try:
        children = list(slot_root.iterdir())
    except OSError as exc:
        raise StorageOperationError(f"cannot list backup slot directory: {exc}") from exc
    if not children:
        return slot_root / device_udid
    matches = [child for child in children if child.name.casefold() == device_udid.casefold()]
    if len(children) != 1 or len(matches) != 1:
        raise StorageOperationError(
            "backup slot must contain exactly one directory matching the configured iPhone UDID"
        )
    child = matches[0]
    child_info = child.lstat()
    if stat.S_ISLNK(child_info.st_mode):
        raise UnsafeBackupPathError("iPhone backup directory must not be a symlink")
    if not stat.S_ISDIR(child_info.st_mode):
        raise StorageOperationError("iPhone backup directory must be a real directory")
    return child


def ensure_directory(root: Path, path: Path, *, mode: int = 0o700) -> Path:
    """Create directories relative to pinned descriptors and fsync each parent."""
    root = Path(os.path.abspath(root))
    target = path_under_root(root, path)
    relative = target.relative_to(root)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    current_fd = _open_directory_beneath(root, root)
    root_dev = os.fstat(current_fd).st_dev
    root_mount_id = mount_id_for_fd(current_fd)
    current_path = root
    try:
        for part in relative.parts:
            current_path = current_path / part
            try:
                os.mkdir(part, mode=mode, dir_fd=current_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise StorageOperationError(f"cannot create directory {current_path}: {exc}") from exc
            next_fd = -1
            try:
                try:
                    next_fd = os.open(part, flags, dir_fd=current_fd)
                except OSError as exc:
                    raise StorageOperationError(f"directory component is not safely openable: {current_path}: {exc}") from exc
                opened = os.fstat(next_fd)
                if not stat.S_ISDIR(opened.st_mode) or opened.st_dev != root_dev:
                    raise StorageOperationError(f"directory component is not a real directory on the backup filesystem: {current_path}")
                if mount_id_for_fd(next_fd) != root_mount_id:
                    raise StorageOperationError(f"directory component crosses a mount boundary: {current_path}")
                # Always repeat the parent barrier, including when mkdir reported
                # EEXIST: a prior attempt may have created the entry but failed fsync.
                os.fsync(current_fd)
                os.close(current_fd)
                current_fd = next_fd
                next_fd = -1
            except OSError as exc:
                raise StorageOperationError(f"cannot durably open directory component {current_path}: {exc}") from exc
            finally:
                if next_fd >= 0:
                    os.close(next_fd)
        return target
    finally:
        os.close(current_fd)


def _open_directory_beneath(root: Path, directory: Path) -> int:
    """Open a directory beneath root using pinned descriptors and O_NOFOLLOW."""
    root = Path(os.path.abspath(root))
    directory = Path(os.path.abspath(directory))
    try:
        relative = directory.relative_to(root)
    except ValueError as exc:
        raise StorageOperationError("directory escapes backup root") from exc
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    current_fd = -1
    try:
        root_info = root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
            raise StorageOperationError("backup root must be a real directory")
        current_fd = os.open(root, flags)
        opened_root = os.fstat(current_fd)
        if (opened_root.st_dev, opened_root.st_ino) != (root_info.st_dev, root_info.st_ino):
            raise StorageOperationError("backup root changed while opening")
        root_mount_id = mount_id_for_fd(current_fd)
        for part in relative.parts:
            next_fd = -1
            try:
                next_fd = os.open(part, flags, dir_fd=current_fd)
                opened = os.fstat(next_fd)
                if not stat.S_ISDIR(opened.st_mode) or opened.st_dev != root_info.st_dev:
                    raise StorageOperationError("directory component is not on the backup filesystem")
                if mount_id_for_fd(next_fd) != root_mount_id:
                    raise StorageOperationError("directory component crosses a mount boundary")
                os.close(current_fd)
                current_fd = next_fd
                next_fd = -1
            finally:
                if next_fd >= 0:
                    os.close(next_fd)
        result = current_fd
        current_fd = -1
        return result
    except StorageOperationError:
        raise
    except (OSError, DurabilityError) as exc:
        raise StorageOperationError(f"cannot securely open directory beneath backup root: {exc}") from exc
    finally:
        if current_fd >= 0:
            os.close(current_fd)



def _rename_noreplace(source_fd: int, source_name: str, destination_fd: int, destination_name: str) -> None:
    """Linux renameat2(RENAME_NOREPLACE): never replace a concurrently-created destination."""
    if _RENAMEAT2 is None:
        raise StorageOperationError("renameat2 is unavailable; refusing a race-prone rename")
    result = _RENAMEAT2(
        source_fd,
        os.fsencode(source_name),
        destination_fd,
        os.fsencode(destination_name),
        1,  # RENAME_NOREPLACE
    )
    if result != 0:
        error = ctypes.get_errno()
        if error in (errno.ENOSYS, errno.EINVAL):
            raise StorageOperationError(
                f"safe renameat2(RENAME_NOREPLACE) is unsupported: {os.strerror(error)}"
            )
        raise OSError(error, os.strerror(error), source_name, destination_name)


def durable_rename(root: Path, source: Path, destination: Path) -> None:
    """Rename through pinned parent descriptors and fsync both namespace parents."""
    source = path_under_root(root, source, allow_missing=False)
    destination = path_under_root(root, destination)
    if source == destination:
        raise StorageOperationError("source and destination paths are identical")
    source_fd = destination_fd = -1
    try:
        source_fd = _open_directory_beneath(root, source.parent)
        destination_fd = _open_directory_beneath(root, destination.parent)
        src_info = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
        if stat.S_ISLNK(src_info.st_mode):
            raise StorageOperationError("rename source cannot be a symlink")
        try:
            os.stat(destination.name, dir_fd=destination_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise StorageOperationError(f"rename destination already exists: {destination}")
        parent_info = os.fstat(destination_fd)
        if src_info.st_dev != parent_info.st_dev:
            raise StorageOperationError("rename would cross filesystem boundaries")
        if mount_id_for_fd(source_fd) != mount_id_for_fd(destination_fd):
            raise StorageOperationError("rename parents cross mount boundaries")
        if stat.S_ISDIR(src_info.st_mode):
            source_entry_fd = os.open(
                source.name,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=source_fd,
            )
            try:
                if mount_id_for_fd(source_entry_fd) != mount_id_for_fd(source_fd):
                    raise StorageOperationError("rename source is a nested mountpoint")
            finally:
                os.close(source_entry_fd)
        _rename_noreplace(source_fd, source.name, destination_fd, destination.name)
        moved_info = os.stat(destination.name, dir_fd=destination_fd, follow_symlinks=False)
        if (moved_info.st_dev, moved_info.st_ino) != (src_info.st_dev, src_info.st_ino):
            # The source name was exchanged after inspection. Return the moved
            # entry only if the original source name is still vacant; otherwise
            # preserve both paths and require operator reconciliation.
            try:
                _rename_noreplace(destination_fd, destination.name, source_fd, source.name)
            except OSError as exc:
                raise StorageOperationError(
                    "rename source identity changed; moved entry preserved at destination for operator recovery"
                ) from exc
            raise StorageOperationError("rename source identity changed during operation; moved entry restored")
        os.fsync(source_fd)
        if destination.parent != source.parent:
            os.fsync(destination_fd)
    except StorageOperationError:
        raise
    except (OSError, DurabilityError) as exc:
        raise StorageOperationError(f"durable rename failed: {exc}") from exc
    finally:
        if destination_fd >= 0:
            os.close(destination_fd)
        if source_fd >= 0:
            os.close(source_fd)


def available_bytes(path: Path) -> int:
    try:
        info = os.statvfs(path)
    except OSError as exc:
        raise StorageOperationError(f"cannot read free space: {exc}") from exc
    return info.f_bavail * info.f_frsize


def safe_remove_tree(root: Path, path: Path) -> None:
    """Remove a staging tree through pinned descriptors without following swapped paths."""
    root = Path(os.path.abspath(root))
    path = path_under_root(root, path, allow_missing=True)
    if path == root:
        raise StorageOperationError("refusing to remove the backup root")
    try:
        parent_fd = _open_directory_beneath(root, path.parent)
    except StorageOperationError:
        if not path.parent.exists():
            # The transaction may have crashed before staging creation, or a
            # prior cleanup may have removed the parent but failed its barrier.
            # Flush the nearest existing ancestor before treating absence as final.
            ancestor = path.parent
            while ancestor != root and not ancestor.exists():
                ancestor = ancestor.parent
            ancestor_fd = _open_directory_beneath(root, ancestor)
            try:
                os.fsync(ancestor_fd)
            except OSError as exc:
                raise StorageOperationError(
                    f"cannot confirm absent staging parent is durable: {exc}"
                ) from exc
            finally:
                os.close(ancestor_fd)
            return
        raise
    root_fd = -1
    try:
        root_fd = _open_directory_beneath(root, root)
        root_dev = os.fstat(root_fd).st_dev
        root_mount_id = mount_id_for_fd(root_fd)
        if mount_id_for_fd(parent_fd) != root_mount_id:
            raise StorageOperationError("staging parent crosses a mount boundary")
        try:
            path_info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            # Retry the parent-directory barrier after an interrupted removal.
            os.fsync(parent_fd)
            return
        if not stat.S_ISDIR(path_info.st_mode) or stat.S_ISLNK(path_info.st_mode):
            raise StorageOperationError("staging path must be a real directory")
        if path_info.st_dev != root_dev:
            raise StorageOperationError("staging tree is on a different filesystem")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        tree_fd = os.open(path.name, flags, dir_fd=parent_fd)
        try:
            opened_root = os.fstat(tree_fd)
            if (opened_root.st_dev, opened_root.st_ino) != (path_info.st_dev, path_info.st_ino):
                raise StorageOperationError("staging tree changed while opening")
            if mount_id_for_fd(tree_fd) != root_mount_id:
                raise StorageOperationError("staging tree root is a nested mountpoint")
            try:
                preflight_tree_mounts(tree_fd, root_mount_id, path)
            except DurabilityError as exc:
                raise StorageOperationError(f"staging tree failed mount preflight: {exc}") from exc

            def remove_contents(directory_fd: int, display_path: Path) -> None:
                with os.scandir(directory_fd) as iterator:
                    names = sorted(entry.name for entry in iterator)
                for name in names:
                    child_path = display_path / name
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if info.st_dev != root_dev or stat.S_ISLNK(info.st_mode):
                        raise StorageOperationError(f"unsafe entry in staging tree: {child_path}")
                    if stat.S_ISDIR(info.st_mode):
                        child_fd = os.open(name, flags, dir_fd=directory_fd)
                        try:
                            opened = os.fstat(child_fd)
                            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                raise StorageOperationError(f"staging directory changed: {child_path}")
                            if mount_id_for_fd(child_fd) != root_mount_id:
                                raise StorageOperationError(f"nested mountpoint in staging tree: {child_path}")
                            remove_contents(child_fd, child_path)
                            os.fsync(child_fd)
                        finally:
                            os.close(child_fd)
                        os.rmdir(name, dir_fd=directory_fd)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        file_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
                        try:
                            opened = os.fstat(file_fd)
                            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                raise StorageOperationError(f"staging file changed: {child_path}")
                            if mount_id_for_fd(file_fd) != root_mount_id:
                                raise StorageOperationError(f"nested mountpoint in staging tree: {child_path}")
                        finally:
                            os.close(file_fd)
                        os.unlink(name, dir_fd=directory_fd)
                    else:
                        raise StorageOperationError(f"unsupported entry in staging tree: {child_path}")
                    os.fsync(directory_fd)

            remove_contents(tree_fd, path)
            os.fsync(tree_fd)
        finally:
            os.close(tree_fd)
        final_info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (final_info.st_dev, final_info.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise StorageOperationError("staging tree identity changed before final removal")
        os.rmdir(path.name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except StorageOperationError:
        raise
    except (OSError, DurabilityError) as exc:
        raise StorageOperationError(f"cannot safely remove staging tree: {exc}") from exc
    finally:
        if root_fd >= 0:
            os.close(root_fd)
        os.close(parent_fd)

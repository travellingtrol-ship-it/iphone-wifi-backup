"""Independent ordinary-copy working generations for incremental backups.

Reflinks are deliberately not used until pymobiledevice3 write semantics are
proven safe. The active generation is never the incremental writer's destination.
"""
from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .durability import DurabilityError, fsync_directory, fsync_tree, mount_id_for_fd
from .generation import MARKER_NAME
from .storage import _open_directory_beneath, available_bytes, path_under_root, safe_remove_tree


class WorkingCopyError(RuntimeError):
    """An independent incremental working copy could not be created safely."""


class WorkingCopyLowSpaceError(WorkingCopyError):
    """Free space crossed the 50 GiB reserve during working-copy creation."""


@dataclass(frozen=True)
class WorkingCopyResult:
    path: Path
    regular_files: int
    bytes_copied: int
    method: str = "ordinary-independent-copy"


class WorkingCopyBuilder:
    def __init__(
        self,
        backup_root: Path,
        storage_mount: Path,
        *,
        min_free_bytes: int = 50 * 1024**3,
        free_space_probe=available_bytes,
    ):
        self.backup_root = Path(backup_root)
        self.storage_mount = Path(storage_mount)
        self.min_free_bytes = min_free_bytes
        self.free_space_probe = free_space_probe

    def _check_space(self, *, required_bytes: int = 0) -> None:
        free = self.free_space_probe(self.storage_mount)
        if required_bytes < 0 or free - required_bytes < self.min_free_bytes:
            raise WorkingCopyLowSpaceError(
                f"working-copy operation would breach configured minimum reserve "
                f"({free} bytes free, {required_bytes} bytes required)"
            )

    def _measure_source(self, source: Path) -> tuple[int, int]:
        source = path_under_root(self.backup_root, source, allow_missing=False)
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            root_info = source.lstat()
            if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
                raise WorkingCopyError("incremental source must be a real directory")
            root_fd = os.open(source, directory_flags)
            backup_root_fd = -1
            try:
                backup_root_fd = os.open(self.backup_root, directory_flags)
                opened_root = os.fstat(root_fd)
                if (opened_root.st_dev, opened_root.st_ino) != (root_info.st_dev, root_info.st_ino):
                    raise WorkingCopyError("incremental source changed while measuring")
                root_mount_id = mount_id_for_fd(root_fd)
                if mount_id_for_fd(backup_root_fd) != root_mount_id:
                    raise WorkingCopyError("incremental source root is a nested mountpoint")
                total = 0
                regular_files = 0

                def walk(directory_fd: int, display_path: Path) -> None:
                    nonlocal total, regular_files
                    with os.scandir(directory_fd) as iterator:
                        names = sorted(entry.name for entry in iterator)
                    for name in names:
                        path = display_path / name
                        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                        if info.st_dev != root_info.st_dev or stat.S_ISLNK(info.st_mode):
                            raise WorkingCopyError(f"unsafe entry in incremental source: {path}")
                        if stat.S_ISDIR(info.st_mode):
                            child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
                            try:
                                opened = os.fstat(child_fd)
                                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                    raise WorkingCopyError(f"source directory changed while measuring: {path}")
                                if mount_id_for_fd(child_fd) != root_mount_id:
                                    raise WorkingCopyError(f"nested mountpoint in incremental source: {path}")
                                walk(child_fd, path)
                            finally:
                                os.close(child_fd)
                        elif stat.S_ISREG(info.st_mode):
                            if info.st_nlink != 1:
                                raise WorkingCopyError(f"hard-linked source file: {path}")
                            file_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
                            try:
                                opened = os.fstat(file_fd)
                                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                    raise WorkingCopyError(f"source file changed while measuring: {path}")
                                if mount_id_for_fd(file_fd) != root_mount_id:
                                    raise WorkingCopyError(f"nested mountpoint in incremental source: {path}")
                            finally:
                                os.close(file_fd)
                            if name != MARKER_NAME:
                                total += info.st_size
                                regular_files += 1
                        else:
                            raise WorkingCopyError(f"unsupported source file type: {path}")

                walk(root_fd, source)
                return total, regular_files
            finally:
                if backup_root_fd >= 0:
                    os.close(backup_root_fd)
                os.close(root_fd)
        except WorkingCopyError:
            raise
        except (OSError, DurabilityError) as exc:
            raise WorkingCopyError(f"cannot estimate incremental source size safely: {exc}") from exc

    def estimate_bytes(self, source: Path) -> int:
        return self._measure_source(source)[0]

    def build(self, source: Path, destination: Path) -> WorkingCopyResult:
        source = path_under_root(self.backup_root, source, allow_missing=False)
        destination = path_under_root(self.backup_root, destination)
        if destination.exists() or destination.is_symlink():
            raise WorkingCopyError(f"working-copy destination already exists: {destination}")
        try:
            source_info = source.lstat()
            if not stat.S_ISDIR(source_info.st_mode):
                raise WorkingCopyError("incremental source must be a real directory")
            parent_info = destination.parent.stat()
            if parent_info.st_dev != source_info.st_dev:
                raise WorkingCopyError("working copy must be created on the source filesystem")
        except OSError as exc:
            raise WorkingCopyError(f"cannot inspect working-copy paths: {exc}") from exc

        estimated, expected_files = self._measure_source(source)
        self._check_space()
        free = self.free_space_probe(self.storage_mount)
        if free - estimated < self.min_free_bytes:
            raise WorkingCopyLowSpaceError(
                f"insufficient reserve for independent copy: {estimated} bytes required plus {self.min_free_bytes / 1024**3:g} GiB"
            )

        try:
            # Open and validate the destination parent against the backup-root
            # mount ID before creating anything beneath it. Create/open the new
            # directory relative to this pinned descriptor.
            destination_parent_fd = _open_directory_beneath(self.backup_root, destination.parent)
            try:
                os.mkdir(destination.name, mode=0o700, dir_fd=destination_parent_fd)
                os.fsync(destination_parent_fd)
                src_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                dst_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                src_fd = -1
                dst_fd = -1
                try:
                    src_fd = os.open(source, src_flags)
                    dst_fd = os.open(destination.name, dst_flags, dir_fd=destination_parent_fd)
                    src_opened = os.fstat(src_fd)
                    if (src_opened.st_dev, src_opened.st_ino) != (source_info.st_dev, source_info.st_ino):
                        raise WorkingCopyError("incremental source changed while opening")
                    root_mount_id = mount_id_for_fd(src_fd)
                    backup_root_fd = os.open(self.backup_root, src_flags)
                    try:
                        if mount_id_for_fd(backup_root_fd) != root_mount_id:
                            raise WorkingCopyError("incremental source root is a nested mountpoint")
                    finally:
                        os.close(backup_root_fd)
                    if os.listxattr(src_fd):
                        raise WorkingCopyError("extended attributes in incremental source are not supported")
                    count, copied = self._copy_directory(src_fd, dst_fd, source_info.st_dev, root_mount_id)
                    source_after = os.fstat(src_fd)
                    if (
                        source_after.st_mtime_ns != src_opened.st_mtime_ns
                        or source_after.st_ctime_ns != src_opened.st_ctime_ns
                    ):
                        raise WorkingCopyError("incremental source directory changed during copy")
                    os.fchmod(dst_fd, stat.S_IMODE(source_info.st_mode) | 0o300)
                    os.utime(dst_fd, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
                    os.fsync(dst_fd)
                finally:
                    if dst_fd >= 0:
                        os.close(dst_fd)
                    if src_fd >= 0:
                        os.close(src_fd)
            finally:
                os.close(destination_parent_fd)
            final_size, final_files = self._measure_source(source)
            if copied != estimated or count != expected_files or (final_size, final_files) != (estimated, expected_files):
                raise WorkingCopyError(
                    "incremental source inventory changed during copy "
                    f"(expected {expected_files} files/{estimated} bytes, copied {count} files/{copied} bytes, "
                    f"final {final_files} files/{final_size} bytes)"
                )
            self._check_space()
            fsync_tree(destination)
            return WorkingCopyResult(destination, count, copied)
        except BaseException:
            try:
                self._remove_partial(destination)
            except Exception as cleanup_error:
                raise WorkingCopyError(
                    f"working-copy creation failed and partial cleanup also failed: {cleanup_error}"
                )
            raise

    def _copy_directory(self, source_fd: int, destination_fd: int, root_device: int, root_mount_id: int) -> tuple[int, int]:
        file_count = 0
        byte_count = 0
        with os.scandir(source_fd) as iterator:
            names = sorted(entry.name for entry in iterator)
        for name in names:
            self._check_space()
            source_info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            if source_info.st_dev != root_device or stat.S_ISLNK(source_info.st_mode):
                raise WorkingCopyError(f"unsafe source entry during copy: {name}")
            if name == MARKER_NAME:
                if not stat.S_ISREG(source_info.st_mode) or source_info.st_nlink != 1:
                    raise WorkingCopyError("generation marker is not a single-link regular file")
                marker_fd = os.open(
                    name,
                    getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=source_fd,
                )
                try:
                    marker_opened = os.fstat(marker_fd)
                    if (marker_opened.st_dev, marker_opened.st_ino) != (source_info.st_dev, source_info.st_ino):
                        raise WorkingCopyError("generation marker changed during copy")
                    if mount_id_for_fd(marker_fd) != root_mount_id:
                        raise WorkingCopyError("generation marker is on a nested mount")
                finally:
                    os.close(marker_fd)
                continue
            if stat.S_ISDIR(source_info.st_mode):
                os.mkdir(name, mode=stat.S_IMODE(source_info.st_mode) | 0o300, dir_fd=destination_fd)
                child_source = -1
                child_destination = -1
                try:
                    child_source = os.open(
                        name,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=source_fd,
                    )
                    child_destination = os.open(
                        name,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=destination_fd,
                    )
                    opened = os.fstat(child_source)
                    if (opened.st_dev, opened.st_ino) != (source_info.st_dev, source_info.st_ino):
                        raise WorkingCopyError(f"source directory changed during copy: {name}")
                    if mount_id_for_fd(child_source) != root_mount_id:
                        raise WorkingCopyError(f"nested mountpoint in incremental source: {name}")
                    if os.listxattr(child_source):
                        raise WorkingCopyError(f"extended attributes are unsupported: {name}")
                    sub_count, sub_bytes = self._copy_directory(child_source, child_destination, root_device, root_mount_id)
                    source_after = os.fstat(child_source)
                    if (
                        source_after.st_mtime_ns != opened.st_mtime_ns
                        or source_after.st_ctime_ns != opened.st_ctime_ns
                    ):
                        raise WorkingCopyError(f"source directory changed during copy: {name}")
                    os.fchmod(child_destination, stat.S_IMODE(source_info.st_mode) | 0o300)
                    os.utime(child_destination, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
                    os.fsync(child_destination)
                finally:
                    if child_destination >= 0:
                        os.close(child_destination)
                    if child_source >= 0:
                        os.close(child_source)
                file_count += sub_count
                byte_count += sub_bytes
            elif stat.S_ISREG(source_info.st_mode):
                if source_info.st_nlink != 1:
                    raise WorkingCopyError(f"hard-linked source file: {name}")
                src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                src_file = -1
                dst_file = -1
                digest = hashlib.sha256()
                copied_file = 0
                try:
                    src_file = os.open(name, src_flags, dir_fd=source_fd)
                    dst_file = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        stat.S_IMODE(source_info.st_mode),
                        dir_fd=destination_fd,
                    )
                    opened = os.fstat(src_file)
                    if (opened.st_dev, opened.st_ino) != (source_info.st_dev, source_info.st_ino) or opened.st_nlink != 1:
                        raise WorkingCopyError(f"source file changed during copy: {name}")
                    if mount_id_for_fd(src_file) != root_mount_id:
                        raise WorkingCopyError(f"nested mountpoint in incremental source: {name}")
                    if os.listxattr(src_file):
                        raise WorkingCopyError(f"extended attributes are unsupported: {name}")
                    while True:
                        block = os.read(src_file, 1024 * 1024)
                        if not block:
                            break
                        self._check_space(required_bytes=len(block))
                        digest.update(block)
                        view = memoryview(block)
                        while view:
                            written = os.write(dst_file, view)
                            view = view[written:]
                        copied_file += len(block)
                    after = os.fstat(src_file)
                    if (
                        after.st_size != source_info.st_size
                        or after.st_mtime_ns != source_info.st_mtime_ns
                        or after.st_ctime_ns != source_info.st_ctime_ns
                        or copied_file != source_info.st_size
                    ):
                        raise WorkingCopyError(f"source file changed while copying: {name}")
                    os.fchmod(dst_file, stat.S_IMODE(source_info.st_mode))
                    os.utime(dst_file, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
                    os.fsync(dst_file)
                finally:
                    if dst_file >= 0:
                        os.close(dst_file)
                    if src_file >= 0:
                        os.close(src_file)
                verify_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=destination_fd)
                try:
                    copied_digest = hashlib.sha256()
                    while True:
                        block = os.read(verify_fd, 1024 * 1024)
                        if not block:
                            break
                        copied_digest.update(block)
                finally:
                    os.close(verify_fd)
                if copied_digest.digest() != digest.digest():
                    raise WorkingCopyError(f"destination content hash mismatch: {name}")
                file_count += 1
                byte_count += copied_file
            else:
                raise WorkingCopyError(f"unsupported source file type: {name}")
        os.fsync(destination_fd)
        return file_count, byte_count

    def _remove_partial(self, root: Path) -> None:
        try:
            safe_remove_tree(self.backup_root, root)
        except Exception as exc:
            raise WorkingCopyError(f"cannot safely remove partial working copy: {exc}") from exc

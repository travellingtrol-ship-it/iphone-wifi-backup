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

from .durability import fsync_directory, fsync_tree
from .generation import MARKER_NAME
from .storage import available_bytes, path_under_root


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

    def _check_space(self) -> None:
        free = self.free_space_probe(self.storage_mount)
        if free < self.min_free_bytes:
            raise WorkingCopyLowSpaceError(
                f"working-copy operation stopped below configured minimum reserve ({free} bytes free)"
            )

    def _measure_source(self, source: Path) -> tuple[int, int]:
        source = path_under_root(self.backup_root, source, allow_missing=False)
        try:
            root_info = source.lstat()
            if not stat.S_ISDIR(root_info.st_mode):
                raise WorkingCopyError("incremental source must be a real directory")
            total = 0
            regular_files = 0
            stack = [source]
            while stack:
                current = stack.pop()
                with os.scandir(current) as iterator:
                    entries = list(iterator)
                for entry in entries:
                    path = Path(entry.path)
                    info = path.lstat()
                    if info.st_dev != root_info.st_dev or stat.S_ISLNK(info.st_mode):
                        raise WorkingCopyError(f"unsafe entry in incremental source: {path}")
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(path)
                    elif stat.S_ISREG(info.st_mode):
                        if info.st_nlink != 1:
                            raise WorkingCopyError(f"hard-linked source file: {path}")
                        if path.name != MARKER_NAME:
                            total += info.st_size
                            regular_files += 1
                    else:
                        raise WorkingCopyError(f"unsupported source file type: {path}")
            return total, regular_files
        except WorkingCopyError:
            raise
        except OSError as exc:
            raise WorkingCopyError(f"cannot estimate incremental source size: {exc}") from exc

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
                f"insufficient reserve for independent copy: need {estimated} bytes plus {self.min_free_bytes / 1024**3:g} GiB"
            )

        try:
            destination.mkdir(mode=0o700)
            fsync_directory(destination.parent)
            src_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            dst_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            src_fd = -1
            dst_fd = -1
            try:
                src_fd = os.open(source, src_flags)
                dst_fd = os.open(destination, dst_flags)
                src_opened = os.fstat(src_fd)
                if (src_opened.st_dev, src_opened.st_ino) != (source_info.st_dev, source_info.st_ino):
                    raise WorkingCopyError("incremental source changed while opening")
                if os.listxattr(src_fd):
                    raise WorkingCopyError("extended attributes in incremental source are not supported")
                count, copied = self._copy_directory(src_fd, dst_fd, source_info.st_dev)
                source_after = os.fstat(src_fd)
                if (
                    source_after.st_mtime_ns != src_opened.st_mtime_ns
                    or source_after.st_ctime_ns != src_opened.st_ctime_ns
                ):
                    raise WorkingCopyError("incremental source directory changed during copy")
                os.fchmod(dst_fd, stat.S_IMODE(source_info.st_mode))
                os.utime(dst_fd, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
                os.fsync(dst_fd)
            finally:
                if dst_fd >= 0:
                    os.close(dst_fd)
                if src_fd >= 0:
                    os.close(src_fd)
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

    def _copy_directory(self, source_fd: int, destination_fd: int, root_device: int) -> tuple[int, int]:
        file_count = 0
        byte_count = 0
        with os.scandir(source_fd) as iterator:
            names = sorted(entry.name for entry in iterator)
        for name in names:
            if name == MARKER_NAME:
                continue
            self._check_space()
            source_info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            if source_info.st_dev != root_device or stat.S_ISLNK(source_info.st_mode):
                raise WorkingCopyError(f"unsafe source entry during copy: {name}")
            if stat.S_ISDIR(source_info.st_mode):
                os.mkdir(name, mode=stat.S_IMODE(source_info.st_mode), dir_fd=destination_fd)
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
                    if os.listxattr(child_source):
                        raise WorkingCopyError(f"extended attributes are unsupported: {name}")
                    sub_count, sub_bytes = self._copy_directory(child_source, child_destination, root_device)
                    source_after = os.fstat(child_source)
                    if (
                        source_after.st_mtime_ns != opened.st_mtime_ns
                        or source_after.st_ctime_ns != opened.st_ctime_ns
                    ):
                        raise WorkingCopyError(f"source directory changed during copy: {name}")
                    os.fchmod(child_destination, stat.S_IMODE(source_info.st_mode))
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
                    if os.listxattr(src_file):
                        raise WorkingCopyError(f"extended attributes are unsupported: {name}")
                    while True:
                        block = os.read(src_file, 1024 * 1024)
                        if not block:
                            break
                        self._check_space()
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
        if not root.exists() and not root.is_symlink():
            return
        root = path_under_root(self.backup_root, root, allow_missing=False)
        info = root.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkingCopyError("partial working-copy path is not a real directory")

        def remove_contents(directory: Path) -> None:
            with os.scandir(directory) as iterator:
                entries = list(iterator)
            for entry in entries:
                child = Path(entry.path)
                child_info = child.lstat()
                if child_info.st_dev != info.st_dev or stat.S_ISLNK(child_info.st_mode):
                    raise WorkingCopyError(f"unsafe partial-copy entry: {child}")
                if stat.S_ISDIR(child_info.st_mode):
                    remove_contents(child)
                    os.rmdir(child)
                elif stat.S_ISREG(child_info.st_mode) and child_info.st_nlink == 1:
                    os.unlink(child)
                else:
                    raise WorkingCopyError(f"unsupported partial-copy entry: {child}")
                fsync_directory(directory)

        remove_contents(root)
        os.rmdir(root)
        fsync_directory(root.parent)

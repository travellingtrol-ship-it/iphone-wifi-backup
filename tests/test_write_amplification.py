from __future__ import annotations

import builtins
import hashlib
import fcntl
import logging
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from iphone_backup.inplace import InPlaceBackupUpdater
from iphone_backup.models import (
    DurabilityEvidence,
    PersistentState,
    SchedulerState,
    Slot,
    VerificationEvidence,
    VerificationLevel,
)
from iphone_backup.generation import GenerationMarker, write_marker
from iphone_backup.state_store import StateStore


DEVICE = "device-1"
GIB = 1024**3
FICLONE = 0x40049409
DELTA_BYTES = 4096


class FakeStorageGuard:
    def validate(self):
        return "ext4"

    def validate_path_on_mount(self, path: Path):
        return True


class FakeVerifier:
    def __init__(self):
        self.verified_paths = []

    def verify(self, path: Path, *, allow_in_progress: bool = False):
        self.verified_paths.append(Path(path))
        return VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=2,
            manifest_ok=True,
            details="test payload audit",
        )


class DeltaOnlyWriter:
    """A writer that changes only a known, small payload delta."""

    def __init__(self, config, *, free_space_probe, on_started, on_stopped, logger):
        self.config = config
        self.on_started = on_started
        self.on_stopped = on_stopped

    def run(self, destination_parent: Path, *, full: bool, storage_mount: Path) -> int:
        assert full is False
        target = Path(destination_parent) / self.config.device_udid
        if self.on_started:
            self.on_started(os.getpid())

        fd = os.open(target / "delta.bin", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, b"D" * DELTA_BYTES)
        finally:
            os.close(fd)

        for name, value in (("Info.plist", b"updated-info"), ("Status.plist", b"updated-status")):
            fd = os.open(target / name, os.O_WRONLY | os.O_TRUNC)
            try:
                os.write(fd, value)
            finally:
                os.close(fd)

        if self.on_stopped:
            self.on_stopped()
        return 0


def _generation(path: Path, slot: Slot, *, now: datetime, payload_size: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for name, data in (
        ("Manifest.plist", b"manifest"),
        ("Manifest.db", b"database"),
        ("Info.plist", b"info"),
        ("Status.plist", b"status"),
    ):
        (path / name).write_bytes(data)
    # A sparse 300 GiB payload gives the test realistic file size without
    # consuming 300 GiB of test-runner storage.
    with (path / "large-existing-payload.bin").open("wb") as stream:
        stream.truncate(payload_size)
    write_marker(
        path,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=slot,
            device_udid=DEVICE,
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=now - timedelta(days=10),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.PAYLOAD_AUDIT,
                verified_at=now - timedelta(days=10),
                file_count=1,
                manifest_ok=True,
                details="test payload audit",
            ),
            durability=DurabilityEvidence(
                method="fsync-files-and-directories+syncfs",
                filesystem_type="ext4",
                regular_files=6,
                completed_at=now - timedelta(days=10),
            ),
        ),
    )


def _inventory(root: Path) -> dict[str, tuple[int, int, int, int, int]]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            info = path.stat()
            result[str(path.relative_to(root))] = (
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
            )
    return result


def test_incremental_writes_only_known_delta_and_never_copies_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = tmp_path / "ssd"
    backup_root = mount / "iPhone-Backups"
    state_directory = tmp_path / "internal" / "state"
    mount.mkdir()
    backup_root.mkdir(parents=True)
    state_directory.mkdir(parents=True)
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    target = backup_root / "Backup-A" / DEVICE
    anchor = backup_root / "Backup-B" / DEVICE
    large_payload_size = 300 * GIB
    _generation(target, Slot.A, now=now, payload_size=large_payload_size)
    _generation(anchor, Slot.B, now=now, payload_size=large_payload_size)
    protected_sentinel = anchor / "protected-sentinel.bin"
    protected_sentinel.write_bytes(b"protected-generation-content" * 4096)
    protected_sentinel_hash = hashlib.sha256(protected_sentinel.read_bytes()).hexdigest()

    store = StateStore(state_directory / "state.json")
    store.save(
        PersistentState(
            scheduler=SchedulerState(
                last_success_at=now - timedelta(days=6),
                last_full_a_at=now - timedelta(days=30),
                last_full_b_at=now - timedelta(days=20),
                last_slot=Slot.B,
            )
        ),
        expected_revision=None,
    )

    config = SimpleNamespace(
        backup_root=backup_root,
        storage_mountpoint=mount,
        state_directory=state_directory,
        device_udid=DEVICE,
        pymobiledevice3=Path("/usr/bin/pymobiledevice3"),
        backup_timeout_seconds=3600,
        space_check_interval_seconds=30,
        graceful_stop_seconds=30,
        terminate_seconds=10,
        kill_reap_seconds=10,
        min_free_bytes=50 * GIB,
        initial_full_backup_estimate_bytes=350 * GIB,
    )
    verifier = FakeVerifier()
    updater = InPlaceBackupUpdater(
        config,
        FakeStorageGuard(),
        store,
        verifier,
        free_space_probe=lambda path, timestamp: 500 * GIB,
        logger=logging.getLogger("test-write-amplification"),
    )
    monkeypatch.setattr("iphone_backup.inplace.PymobiledeviceBackupTool", DeltaOnlyWriter)

    protected_before = _inventory(anchor)
    target_inode_before = target.stat().st_ino
    anchor_inode_before = anchor.stat().st_ino
    real_read_bytes = Path.read_bytes
    real_path_open = Path.open
    real_builtin_open = builtins.open
    real_os_read = os.read
    real_os_open = os.open
    real_os_pread = getattr(os, "pread", None)
    real_os_pwrite = getattr(os, "pwrite", None)
    real_os_writev = getattr(os, "writev", None)
    real_os_pwritev = getattr(os, "pwritev", None)
    real_os_ftruncate = os.ftruncate
    real_os_truncate = os.truncate

    # Count bytes written by the writer and the runner, attributed to the
    # actual file descriptor target. Metadata/journal writes are measured too.
    writes: dict[str, int] = {}
    real_write = os.write

    def tracked_write(fd: int, data) -> int:
        try:
            path = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            path = "<unknown>"
        written = real_write(fd, data)
        writes[path] = writes.get(path, 0) + written
        return written

    def forbidden(*args, **kwargs):
        raise AssertionError("whole-generation copy/clone operation was invoked")

    for name in ("copy", "copy2", "copyfile", "copytree", "copyfileobj"):
        monkeypatch.setattr(shutil, name, forbidden)
    for name in ("copy_file_range", "sendfile", "link"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, forbidden)
    real_ioctl = fcntl.ioctl

    def reject_clone(fd, request, *args, **kwargs):
        if request == FICLONE:
            raise AssertionError("reflink clone operation was invoked")
        return real_ioctl(fd, request, *args, **kwargs)

    monkeypatch.setattr(fcntl, "ioctl", reject_clone)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "write", tracked_write)

    # A content-hash pass over the existing large target payload would read
    # the whole file. The normal incremental path is permitted to stat/fsync it.
    def no_large_payload_read(path: Path):
        if Path(path).name == "large-existing-payload.bin":
            raise AssertionError("incremental path read the entire existing payload")
        return real_read_bytes(path)

    def no_large_payload_open(self, mode="r", *args, **kwargs):
        if self.name == "large-existing-payload.bin" and ("r" in mode or "+" in mode):
            raise AssertionError("incremental path opened the entire existing payload for reading")
        return real_path_open(self, mode, *args, **kwargs)

    def no_large_builtin_open(file, mode="r", *args, **kwargs):
        try:
            candidate = Path(file)
        except TypeError:
            candidate = None
        if candidate is not None and candidate.name == "large-existing-payload.bin" and ("r" in mode or "+" in mode):
            raise AssertionError("incremental path opened the entire existing payload for reading")
        return real_builtin_open(file, mode, *args, **kwargs)

    def no_large_os_read(fd: int, size: int):
        try:
            path = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            path = ""
        if path.endswith("large-existing-payload.bin"):
            raise AssertionError("incremental path read the entire existing payload through os.read")
        return real_os_read(fd, size)

    def descriptor_path(fd: int) -> str:
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return ""

    def no_large_os_open(file, flags, *args, **kwargs):
        try:
            candidate = Path(file)
        except TypeError:
            candidate = None
        if candidate is not None:
            is_protected = candidate == anchor or anchor in candidate.parents
            is_large_target = candidate.name == "large-existing-payload.bin"
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_CREAT):
                if is_protected:
                    raise AssertionError("incremental path opened the protected generation for writing")
                if is_large_target:
                    raise AssertionError("incremental path opened the existing payload for writing")
        return real_os_open(file, flags, *args, **kwargs)

    def no_large_ftruncate(fd: int, length: int):
        opened_path = descriptor_path(fd)
        if opened_path.startswith(str(anchor) + os.sep):
            raise AssertionError("incremental path truncated the protected generation")
        if opened_path.endswith("large-existing-payload.bin"):
            raise AssertionError("incremental path truncated the existing payload")
        return real_os_ftruncate(fd, length)

    def no_large_truncate(path, length: int, *args, **kwargs):
        candidate = Path(path)
        if candidate == anchor or anchor in candidate.parents:
            raise AssertionError("incremental path truncated the protected generation")
        if candidate.name == "large-existing-payload.bin":
            raise AssertionError("incremental path truncated the existing payload")
        return real_os_truncate(path, length, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", no_large_payload_read)
    monkeypatch.setattr(Path, "open", no_large_payload_open)
    monkeypatch.setattr(builtins, "open", no_large_builtin_open)
    monkeypatch.setattr(os, "read", no_large_os_read)
    monkeypatch.setattr(os, "open", no_large_os_open)
    monkeypatch.setattr(os, "ftruncate", no_large_ftruncate)
    monkeypatch.setattr(os, "truncate", no_large_truncate)
    if real_os_pread is not None:
        def no_large_os_pread(fd: int, size: int, offset: int):
            try:
                path = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                path = ""
            if path.endswith("large-existing-payload.bin"):
                raise AssertionError("incremental path read the entire existing payload through os.pread")
            return real_os_pread(fd, size, offset)
        monkeypatch.setattr(os, "pread", no_large_os_pread)
    if real_os_pwrite is not None:
        def no_large_os_pwrite(fd: int, data, offset: int):
            if descriptor_path(fd).endswith("large-existing-payload.bin"):
                raise AssertionError("incremental path wrote into the existing payload through os.pwrite")
            return real_os_pwrite(fd, data, offset)
        monkeypatch.setattr(os, "pwrite", no_large_os_pwrite)
    if real_os_writev is not None:
        def no_large_os_writev(fd: int, buffers):
            path = descriptor_path(fd)
            if path.startswith(str(anchor) + os.sep):
                raise AssertionError("incremental path wrote into the protected generation through os.writev")
            if path.endswith("large-existing-payload.bin"):
                raise AssertionError("incremental path wrote into the existing payload through os.writev")
            return real_os_writev(fd, buffers)
        monkeypatch.setattr(os, "writev", no_large_os_writev)
    if real_os_pwritev is not None:
        def no_large_os_pwritev(fd: int, buffers, offset: int):
            path = descriptor_path(fd)
            if path.startswith(str(anchor) + os.sep):
                raise AssertionError("incremental path wrote into the protected generation through os.pwritev")
            if path.endswith("large-existing-payload.bin"):
                raise AssertionError("incremental path wrote into the existing payload through os.pwritev")
            return real_os_pwritev(fd, buffers, offset)
        monkeypatch.setattr(os, "pwritev", no_large_os_pwritev)

    result = updater.run(
        slot="A",
        device=SimpleNamespace(udid=DEVICE, host="192.0.2.10"),
        now=now,
        full_requested=False,
    )

    # Restore the normal reader for the after-run content inventory.
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    monkeypatch.setattr(Path, "open", real_path_open)
    monkeypatch.setattr(builtins, "open", real_builtin_open)
    assert result == "backup-complete:A:incremental:in-place"
    assert verifier.verified_paths == [anchor, target]
    assert target.stat().st_ino == target_inode_before
    assert anchor.stat().st_ino == anchor_inode_before
    assert _inventory(anchor) == protected_before
    assert hashlib.sha256(protected_sentinel.read_bytes()).hexdigest() == protected_sentinel_hash
    assert not any(path.startswith(str(anchor) + os.sep) for path in writes)
    assert (target / "large-existing-payload.bin").stat().st_size == large_payload_size
    assert writes.get(str(target / "delta.bin"), 0) == DELTA_BYTES
    assert writes.get(str(target / "large-existing-payload.bin"), 0) == 0

    # Payload writes are exactly the known delta; all other writes are bounded
    # plist/marker/journal records, not another copy of the 300 GiB generation.
    payload_write_total = sum(
        size for path, size in writes.items()
        if path.startswith(str(target) + os.sep)
        and not Path(path).name.startswith((".iphone-backup-generation.json", ".iphone-backup-in-progress.json"))
        and Path(path).name not in {
            "Info.plist",
            "Status.plist",
            "Manifest.plist",
            "Manifest.db",
        }
    )
    assert payload_write_total == DELTA_BYTES
    assert sum(writes.values()) < DELTA_BYTES + 128 * 1024

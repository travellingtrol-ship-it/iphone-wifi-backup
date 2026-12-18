from datetime import datetime, timezone
import errno
import os
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.generation import GenerationMarker, MARKER_NAME, write_marker
from iphone_backup.models import Slot, VerificationEvidence, VerificationLevel
from iphone_backup.working_copy import (
    WorkingCopyBuilder,
    WorkingCopyError,
    WorkingCopyLowSpaceError,
)


def create_source(root: Path) -> Path:
    source = root / "Backup-A" / "device-1"
    source.mkdir(parents=True)
    (source / "Manifest.plist").write_bytes(b"manifest")
    nested = source / "nested"
    nested.mkdir()
    (nested / "payload").write_bytes(b"payload-data")
    write_marker(
        source,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.A,
            device_udid="device-1",
            backup_format="mobilebackup2",
            tool_version="test-tool",
            created_at=datetime.now(timezone.utc),
            full_backup=True,
            parent_uuid=None,
            verification=VerificationEvidence(
                level=VerificationLevel.ENCRYPTED_MANIFEST,
                verified_at=datetime.now(timezone.utc),
                file_count=2,
                manifest_ok=True,
            ),
        ),
    )
    return source


def test_working_copy_is_independent_and_omits_old_generation_marker(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    destination = root / ".staging" / "tx-1" / "device-1"
    destination.parent.mkdir(parents=True)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)

    result = builder.build(source, destination)

    assert result.method == "ordinary-independent-copy"
    assert result.regular_files == 2
    assert result.bytes_copied == len(b"manifest") + len(b"payload-data")
    assert not (destination / MARKER_NAME).exists()
    assert (destination / "Manifest.plist").read_bytes() == b"manifest"
    assert (destination / "nested" / "payload").read_bytes() == b"payload-data"

    (destination / "nested" / "payload").write_bytes(b"changed")
    assert (source / "nested" / "payload").read_bytes() == b"payload-data"


def test_working_copy_rejects_symlink_source(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = root / "Backup-A" / "device-1"
    source.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (source / "link").symlink_to(outside)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)

    with pytest.raises(WorkingCopyError, match="unsafe entry"):
        builder.build(source, destination)
    assert not destination.exists()


def test_working_copy_rejects_hardlinked_source_file(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = root / "Backup-A" / "device-1"
    source.mkdir(parents=True)
    file_path = source / "payload"
    file_path.write_text("data")
    (source / "second-link").hardlink_to(file_path)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)

    with pytest.raises(WorkingCopyError, match="hard-linked"):
        builder.build(source, destination)
    assert not destination.exists()


def test_working_copy_preflight_preserves_50_gib_reserve(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)
    builder = WorkingCopyBuilder(
        root, root, min_free_bytes=100,
        free_space_probe=lambda path: 100 + 1,
    )

    with pytest.raises(WorkingCopyLowSpaceError, match="insufficient reserve"):
        builder.build(source, destination)
    assert source.is_dir()
    assert not destination.exists()


def test_working_copy_cleans_partial_destination_when_space_drops(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)
    checks = iter([1000, 1000, 1000, 0, 0, 0])
    builder = WorkingCopyBuilder(
        root, root, min_free_bytes=100,
        free_space_probe=lambda path: next(checks, 0),
    )

    with pytest.raises(WorkingCopyLowSpaceError):
        builder.build(source, destination)
    assert source.is_dir()
    assert not destination.exists()


def test_working_copy_rejects_source_directory_mutation_during_copy(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)

    class MutatingBuilder(WorkingCopyBuilder):
        def _copy_directory(self, source_fd, destination_fd, root_device, root_mount_id):
            result = super()._copy_directory(source_fd, destination_fd, root_device, root_mount_id)
            (source / "late-added-zero-byte-file").write_bytes(b"")
            return result

    builder = MutatingBuilder(root, root, min_free_bytes=1)
    with pytest.raises(WorkingCopyError, match="source directory changed"):
        builder.build(source, destination)
    assert (source / "late-added-zero-byte-file").exists()
    assert not destination.exists()


def test_working_copy_closes_source_fd_when_destination_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)
    real_open = os.open
    opened_source_fds = []
    failed_destination_open = False

    def failing_open(path, flags, *args, **kwargs):
        nonlocal failed_destination_open
        if (
            path == destination.name
            and kwargs.get("dir_fd") is not None
            and not failed_destination_open
        ):
            failed_destination_open = True
            raise OSError(errno.EACCES, "simulated destination open failure")
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path) == source:
            opened_source_fds.append(fd)
        return fd

    monkeypatch.setattr("iphone_backup.working_copy.os.open", failing_open)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)
    with pytest.raises(OSError, match="simulated destination open failure"):
        builder.build(source, destination)

    assert len(opened_source_fds) == 2  # source inventory and copy descriptors
    for fd in opened_source_fds:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert not destination.exists()


def test_working_copy_space_check_accounts_for_pending_write_block(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    builder = WorkingCopyBuilder(
        root, root, min_free_bytes=100, free_space_probe=lambda path: 105
    )

    with pytest.raises(WorkingCopyLowSpaceError, match="required"):
        builder._check_space(required_bytes=8)


def test_working_copy_rejects_same_device_nested_bind_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.working_copy as working_copy_module

    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    nested = source / "nested-mount"
    nested.mkdir()
    (nested / "outside-data").write_text("preserve")

    def mount_id(fd: int) -> int:
        target = os.readlink(f"/proc/self/fd/{fd}")
        return 2 if target.endswith("/nested-mount") else 1

    monkeypatch.setattr(working_copy_module, "mount_id_for_fd", mount_id)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)

    with pytest.raises(WorkingCopyError, match="nested mountpoint"):
        builder.estimate_bytes(source)


def test_working_copy_rejects_nested_mount_destination_parent_before_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.working_copy as working_copy_module
    from iphone_backup.storage import StorageOperationError

    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    destination_parent = root / ".staging" / "tx"
    destination_parent.mkdir(parents=True)
    destination = destination_parent / "device-1"
    real_open_beneath = working_copy_module._open_directory_beneath

    def reject_destination_mount(backup_root: Path, directory: Path) -> int:
        if Path(directory) == destination_parent:
            raise StorageOperationError("directory component crosses a mount boundary")
        return real_open_beneath(backup_root, directory)

    monkeypatch.setattr(working_copy_module, "_open_directory_beneath", reject_destination_mount)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)

    with pytest.raises(StorageOperationError, match="mount boundary"):
        builder.build(source, destination)

    assert not destination.exists()
    assert (source / "Manifest.plist").read_bytes() == b"manifest"


def test_working_copy_keeps_readonly_source_directories_writable_for_writer(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    source = create_source(root)
    nested = source / "nested"
    nested.chmod(0o555)
    source.chmod(0o555)
    destination = root / ".staging" / "tx" / "device-1"
    destination.parent.mkdir(parents=True)
    builder = WorkingCopyBuilder(root, root, min_free_bytes=1)

    builder.build(source, destination)

    assert destination.stat().st_mode & 0o300 == 0o300
    assert (destination / "nested").stat().st_mode & 0o300 == 0o300
    (destination / "nested" / "writer-can-update").write_text("ok")
    assert (destination / "nested" / "writer-can-update").read_text() == "ok"


def test_measure_source_closes_source_fd_when_backup_root_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.working_copy as working_copy_module

    root = tmp_path / "ssd"
    source = root / "Backup-A" / "device"
    source.mkdir(parents=True)
    builder = WorkingCopyBuilder(root, tmp_path, min_free_bytes=1)
    real_open = working_copy_module.os.open
    opened = []

    def fail_backup_root_open(path, flags, *args, **kwargs):
        if Path(path) == root:
            raise OSError("simulated backup-root open failure")
        fd = real_open(path, flags, *args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(working_copy_module.os, "open", fail_backup_root_open)
    with pytest.raises(WorkingCopyError, match="estimate incremental source"):
        builder.estimate_bytes(source)
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])

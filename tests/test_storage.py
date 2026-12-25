import os
from pathlib import Path

import iphone_backup.storage as storage_module

import pytest

from iphone_backup.storage import (
    StorageOperationError,
    available_bytes,
    durable_rename,
    ensure_directory,
    path_under_root,
    safe_remove_tree,
)


def test_path_under_root_rejects_escape(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    with pytest.raises(StorageOperationError, match="escapes backup root"):
        path_under_root(root, tmp_path / "outside" / "data")


def test_path_under_root_rejects_symlink_component(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageOperationError, match="symlink"):
        path_under_root(root, root / "link" / "payload")


def test_ensure_directory_creates_nested_paths(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    result = ensure_directory(root, root / ".staging" / "tx-1")
    assert result.is_dir()


def test_durable_rename_moves_directory_and_flushes_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    (root / "source").mkdir(parents=True)
    (root / "source" / "payload").write_text("data")
    ensure_directory(root, root / ".rollback")
    destination = root / ".rollback" / "generation"
    real_fsync = os.fsync
    synced = []

    def record_fsync(fd: int) -> None:
        synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
        real_fsync(fd)

    monkeypatch.setattr(storage_module.os, "fsync", record_fsync)
    durable_rename(root, root / "source", destination)
    assert not (root / "source").exists()
    assert (destination / "payload").read_text() == "data"
    assert root in synced
    assert destination.parent in synced


def test_durable_rename_rejects_existing_destination(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    (root / "source").mkdir(parents=True)
    (root / "destination").mkdir()
    with pytest.raises(StorageOperationError, match="destination already exists"):
        durable_rename(root, root / "source", root / "destination")


def test_available_bytes_reports_positive_capacity(tmp_path: Path) -> None:
    assert available_bytes(tmp_path) > 0


def test_durable_rename_rejects_destination_parent_replaced_with_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    source = root / "source"
    destination_parent = root / ".rollback"
    source.mkdir(parents=True)
    destination_parent.mkdir()
    (source / "payload").write_text("data")
    outside = tmp_path / "outside"
    outside.mkdir()
    real_open_directory = storage_module._open_directory_beneath
    calls = 0

    def swap_after_source_parent(root_arg, directory):
        nonlocal calls
        fd = real_open_directory(root_arg, directory)
        calls += 1
        if calls == 1:
            parked = root / ".rollback-real"
            destination_parent.rename(parked)
            destination_parent.symlink_to(outside, target_is_directory=True)
        return fd

    monkeypatch.setattr(storage_module, "_open_directory_beneath", swap_after_source_parent)
    with pytest.raises(StorageOperationError):
        durable_rename(root, source, destination_parent / "generation")

    assert (source / "payload").read_text() == "data"
    assert not (outside / "generation").exists()


def test_safe_remove_tree_removes_nested_staging_tree(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    target = root / ".staging" / "tx"
    (target / "nested").mkdir(parents=True)
    (target / "nested" / "payload").write_text("partial")
    safe_remove_tree(root, target)
    assert not target.exists()


def test_safe_remove_tree_rejects_symlink_without_following_it(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    target = root / ".staging" / "tx"
    target.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("safe")
    (target / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageOperationError, match="symlink in protected tree"):
        safe_remove_tree(root, target)
    assert (outside / "keep").read_text() == "safe"


def test_ensure_directory_rejects_symlink_component(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageOperationError):
        ensure_directory(root, root / "link" / "new")
    assert not (outside / "new").exists()


def test_mountinfo_path_decoder_preserves_unicode_and_decodes_octal_escapes() -> None:
    decoded = storage_module._decode_mountinfo_path(r"/media/Backup-\303\251\040Drive\134folder")
    assert decoded == r"/media/Backup-é Drive\folder"


def test_durable_rename_does_not_replace_destination_created_after_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    source = root / "source"
    source.mkdir(parents=True)
    (source / "payload").write_text("original")
    destination = root / "destination"
    real_rename = storage_module._rename_noreplace
    seen = {}

    def create_destination_then_rename(src_fd, src_name, dst_fd, dst_name):
        destination.mkdir()
        seen["destination_inode"] = destination.stat().st_ino
        return real_rename(src_fd, src_name, dst_fd, dst_name)

    monkeypatch.setattr(storage_module, "_rename_noreplace", create_destination_then_rename)
    with pytest.raises(StorageOperationError, match="durable rename failed"):
        durable_rename(root, source, destination)

    assert (source / "payload").read_text() == "original"
    assert destination.is_dir()
    assert list(destination.iterdir()) == []
    assert destination.stat().st_ino == seen["destination_inode"]


def test_durable_rename_restores_entry_if_source_name_is_exchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    source = root / "source"
    source.mkdir(parents=True)
    (source / "payload").write_text("original")
    parked = root / "parked-original"
    destination = root / "destination"
    real_rename = storage_module._rename_noreplace
    exchanged = False

    def exchange_source_then_rename(src_fd, src_name, dst_fd, dst_name):
        nonlocal exchanged
        if not exchanged:
            exchanged = True
            source.rename(parked)
            source.mkdir()
            (source / "payload").write_text("replacement")
        return real_rename(src_fd, src_name, dst_fd, dst_name)

    monkeypatch.setattr(storage_module, "_rename_noreplace", exchange_source_then_rename)
    with pytest.raises(StorageOperationError, match="rename source identity changed"):
        durable_rename(root, source, destination)

    # The raced replacement is restored to the original source name; the
    # original object remains parked and the destination stays absent.
    assert (source / "payload").read_text() == "replacement"
    assert (parked / "payload").read_text() == "original"
    assert not destination.exists()


def test_safe_remove_tree_preflights_nested_mounts_before_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.durability as durability_module
    import iphone_backup.storage as storage_module

    root = tmp_path / "ssd"
    root.mkdir()
    staging = root / ".staging" / "partial"
    staging.mkdir(parents=True)
    early_file = staging / "a-first-file"
    early_file.write_text("preserve")
    nested = staging / "z-nested-bind-mount"
    nested.mkdir()
    (nested / "outside-data").write_text("preserve")

    def mount_id(fd: int) -> int:
        target = os.readlink(f"/proc/self/fd/{fd}")
        return 2 if target.endswith("/z-nested-bind-mount") else 1

    monkeypatch.setattr(durability_module, "mount_id_for_fd", mount_id)
    monkeypatch.setattr(storage_module, "mount_id_for_fd", mount_id)

    with pytest.raises(StorageOperationError, match="mount preflight"):
        safe_remove_tree(root, staging)

    assert early_file.read_text() == "preserve"
    assert (nested / "outside-data").read_text() == "preserve"


def test_ensure_directory_repeats_parent_fsync_for_existing_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    existing = root / "Backup-A"
    existing.mkdir(parents=True)
    real_fsync = os.fsync
    synced_paths = []

    def recording_fsync(fd: int) -> None:
        synced_paths.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
        real_fsync(fd)

    monkeypatch.setattr(storage_module.os, "fsync", recording_fsync)
    ensure_directory(root, existing)

    assert root in synced_paths


def test_ensure_directory_rejects_same_device_nested_mount_before_descending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    nested = root / "nested-bind"
    nested.mkdir(parents=True)
    real_mount_id = storage_module.mount_id_for_fd

    def fake_mount_id(fd: int) -> int:
        target = os.readlink(f"/proc/self/fd/{fd}")
        if target.endswith("/nested-bind"):
            return 999
        return real_mount_id(fd)

    monkeypatch.setattr(storage_module, "mount_id_for_fd", fake_mount_id)
    with pytest.raises(StorageOperationError, match="mount boundary"):
        ensure_directory(root, nested / "new-child")

    assert not (nested / "new-child").exists()


def test_storage_guard_validates_btrfs_using_mountinfo_source_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import io
    import stat
    from types import SimpleNamespace

    mountpoint = tmp_path / "btrfs-mount"
    mountpoint.mkdir()
    filesystem_uuid = "11111111-2222-4333-8444-555555555555"
    expected_rdev = os.makedev(259, 1)
    device_path = Path("/dev/disk/by-uuid") / filesystem_uuid
    source_path = Path("/dev/fake-btrfs")
    real_stat = Path.stat
    real_open = builtins.open

    def fake_stat(path: Path, *args, **kwargs):
        if path == device_path or path == source_path:
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=expected_rdev)
        if path == mountpoint:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_dev=os.makedev(0, 42))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(storage_module.os.path, "ismount", lambda path: True)
    monkeypatch.setattr(storage_module, "mount_id_for_fd", lambda fd: 36)

    def fake_open(path, *args, **kwargs):
        if path == "/proc/self/mountinfo":
            return io.StringIO(
                f"36 25 0:42 / {mountpoint} rw,relatime - btrfs {source_path} rw\n"
            )
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    guard = storage_module.StorageGuard(mountpoint, filesystem_uuid)

    assert guard.validate() == "btrfs"


def test_safe_remove_tree_retries_parent_barrier_when_target_is_already_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ssd"
    target = root / ".staging" / "tx"
    target.mkdir(parents=True)
    (target / "partial").write_text("data")
    real_fsync = os.fsync
    failed = False

    def fail_parent_barrier_once(fd: int) -> None:
        nonlocal failed
        current = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if current == target.parent and not failed:
            failed = True
            raise OSError("simulated parent fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(storage_module.os, "fsync", fail_parent_barrier_once)
    with pytest.raises(StorageOperationError, match="cannot safely remove"):
        safe_remove_tree(root, target)

    assert not target.exists()
    assert failed

    synced = []
    def record_retry(fd: int) -> None:
        if Path(os.readlink(f"/proc/self/fd/{fd}")) == target.parent:
            synced.append(True)
        real_fsync(fd)

    monkeypatch.setattr(storage_module.os, "fsync", record_retry)
    safe_remove_tree(root, target)
    assert synced


def test_storage_guard_uses_mountinfo_record_for_visible_overmount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins
    import stat
    from types import SimpleNamespace
    import iphone_backup.storage as storage_module

    mountpoint = tmp_path / "backup"
    mountpoint.mkdir()
    guard = storage_module.StorageGuard(mountpoint, "test-uuid")
    block_info = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 1))
    real_stat = Path.stat

    def fake_path_stat(path: Path, *args, **kwargs):
        if path == guard.device_path or str(path) == "/dev/disk/by-uuid/test-uuid":
            return block_info
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_path_stat)
    monkeypatch.setattr(storage_module.os.path, "ismount", lambda path: True)
    monkeypatch.setattr(storage_module, "mount_id_for_fd", lambda fd: 22)
    visible_path = str(mountpoint.resolve())
    mountinfo = (
        f"21 1 0:41 / {visible_path} rw - ext4 /dev/other rw\n"
        f"22 1 0:42 / {visible_path} rw - btrfs /dev/disk/by-uuid/test-uuid rw\n"
    )
    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if path == "/proc/self/mountinfo":
            from io import StringIO
            return StringIO(mountinfo)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    assert guard.validate() == "btrfs"


def test_storage_guard_rejects_backup_root_on_nested_same_device_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mountpoint = tmp_path / "external"
    backup_root = mountpoint / "iPhone-Backups"
    backup_root.mkdir(parents=True)
    guard = storage_module.StorageGuard(mountpoint, "test-uuid")
    guard._validated_mount_id = 10

    def mount_id(fd: int) -> int:
        target = os.readlink(f"/proc/self/fd/{fd}")
        return 11 if target.endswith("/iPhone-Backups") else 10

    monkeypatch.setattr(storage_module, "mount_id_for_fd", mount_id)
    with pytest.raises(storage_module.StorageIdentityError, match="mount boundary"):
        guard.validate_path_on_mount(backup_root)


def test_resolve_device_backup_path_preserves_legacy_udid_directory_spelling(tmp_path: Path) -> None:
    backup_root = tmp_path / "ssd"
    slot_root = backup_root / "Backup-A"
    legacy_name = "abcdef0123456789"
    legacy_path = slot_root / legacy_name
    legacy_path.mkdir(parents=True)

    resolved = storage_module.resolve_device_backup_path(
        backup_root, slot_root, legacy_name.upper()
    )

    assert resolved == legacy_path
    assert resolved.name == legacy_name


def test_resolve_device_backup_path_symlink_is_operator_required(tmp_path: Path) -> None:
    from iphone_backup.errors import classify_error
    from iphone_backup.storage import UnsafeBackupPathError

    backup_root = tmp_path / "ssd"
    slot_root = backup_root / "Backup-A"
    slot_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (slot_root / "device-1").symlink_to(outside, target_is_directory=True)

    with pytest.raises(UnsafeBackupPathError, match="must not be a symlink") as raised:
        storage_module.resolve_device_backup_path(backup_root, slot_root, "device-1")

    assert classify_error(raised.value) == "needs_operator"


def test_resolve_device_backup_path_rejects_multiple_or_unrelated_children(tmp_path: Path) -> None:
    backup_root = tmp_path / "ssd"
    slot_root = backup_root / "Backup-A"
    (slot_root / "abcdef0123456789").mkdir(parents=True)
    (slot_root / "unexpected").mkdir()

    with pytest.raises(StorageOperationError, match="exactly one directory"):
        storage_module.resolve_device_backup_path(
            backup_root, slot_root, "ABCDEF0123456789"
        )

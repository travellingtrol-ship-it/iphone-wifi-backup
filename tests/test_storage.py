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


def test_durable_rename_moves_directory_and_flushes_namespace(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    (root / "source").mkdir(parents=True)
    (root / "source" / "payload").write_text("data")
    ensure_directory(root, root / ".rollback")
    destination = root / ".rollback" / "generation"
    durable_rename(root, root / "source", destination)
    assert not (root / "source").exists()
    assert (destination / "payload").read_text() == "data"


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

    def create_destination_then_rename(src_fd, src_name, dst_fd, dst_name):
        destination.mkdir()
        (destination / "keep").write_text("foreign")
        return real_rename(src_fd, src_name, dst_fd, dst_name)

    monkeypatch.setattr(storage_module, "_rename_noreplace", create_destination_then_rename)
    with pytest.raises(StorageOperationError, match="durable rename failed"):
        durable_rename(root, source, destination)

    assert (source / "payload").read_text() == "original"
    assert (destination / "keep").read_text() == "foreign"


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

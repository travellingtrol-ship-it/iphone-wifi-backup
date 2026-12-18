import json
import os
from pathlib import Path

import pytest

from iphone_backup.durability import (
    DurabilityError,
    atomic_write_json,
    durable_candidate,
    fsync_tree,
)


def test_atomic_write_json_replaces_complete_document(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_json(target, {"phase": "PREPARING", "sequence": 1})
    assert json.loads(target.read_text()) == {"phase": "PREPARING", "sequence": 1}
    atomic_write_json(target, {"phase": "COMMITTED", "sequence": 2})
    assert json.loads(target.read_text()) == {"phase": "COMMITTED", "sequence": 2}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_fsync_tree_flushes_nested_regular_files(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    (root / "nested").mkdir(parents=True)
    (root / "one").write_bytes(b"payload-one")
    (root / "nested" / "two").write_bytes(b"payload-two")
    assert fsync_tree(root) == 2


def test_fsync_tree_rejects_symlink(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("outside")
    (root / "link").symlink_to(outside)
    with pytest.raises(DurabilityError, match="unsupported special file"):
        fsync_tree(root)


def test_fsync_tree_rejects_hardlinks(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    source = root / "payload"
    source.write_text("payload")
    os.link(source, root / "second-name")
    with pytest.raises(DurabilityError, match="hard-linked file"):
        fsync_tree(root)


def test_fsync_tree_rejects_mount_boundary_by_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    payload = root / "payload"
    payload.write_text("payload")
    import iphone_backup.durability as durability

    real_stat = os.stat

    class DifferentDevice:
        def __init__(self, info):
            self._info = info
        def __getattr__(self, name):
            return getattr(self._info, name)
        @property
        def st_dev(self):
            return self._info.st_dev + 1

    def fake_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path == "payload" and kwargs.get("dir_fd") is not None:
            return DifferentDevice(info)
        return info

    monkeypatch.setattr(durability.os, "stat", fake_stat)
    with pytest.raises(DurabilityError, match="mount/device boundary"):
        fsync_tree(root)


@pytest.mark.skipif(not hasattr(os, "uname") or os.uname().sysname != "Linux",
                    reason="durable_candidate requires Linux syncfs")
def test_durable_candidate_records_barrier_evidence(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    (root / "payload").write_text("payload")
    evidence = durable_candidate(root, filesystem_type="ext4")
    assert evidence["method"] == "fsync-files-and-directories+syncfs"
    assert evidence["regular_files"] == 1
    assert isinstance(evidence["completed_unix_ns"], int)


def test_atomic_write_json_refuses_symlinked_parent_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    internal = tmp_path / "internal"
    internal.mkdir()
    (internal / "state").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        atomic_write_json(internal / "state" / "state.json", {"phase": "COMMITTED"})

    assert list(outside.iterdir()) == []



@pytest.mark.skipif(not hasattr(os, "uname") or os.uname().sysname != "Linux",
                    reason="durable_candidate requires Linux syncfs")
def test_durable_candidate_uses_pinned_root_for_syncfs(tmp_path: Path, monkeypatch) -> None:
    import iphone_backup.durability as durability

    root = tmp_path / "candidate"
    root.mkdir()
    (root / "payload").write_text("payload")
    seen = []

    def record_sync(fd, *, label):
        info = os.fstat(fd)
        seen.append((info.st_dev, info.st_ino, label))

    monkeypatch.setattr(durability, "sync_filesystem_fd", record_sync)
    evidence = durability.durable_candidate(root, filesystem_type="ext4")

    info = root.stat()
    assert seen == [(info.st_dev, info.st_ino, str(root))]
    assert evidence["regular_files"] == 1


def test_ensure_directory_path_nofollow_fsyncs_parent_for_new_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.durability as durability

    calls = []
    real_fsync = durability.os.fsync

    def record_fsync(fd: int) -> None:
        info = os.fstat(fd)
        calls.append((info.st_dev, info.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(durability.os, "fsync", record_fsync)
    target = tmp_path / "new-parent" / "new-child"
    fd = durability.ensure_directory_path_nofollow(target)
    os.close(fd)

    assert target.is_dir()
    expected_parents = {
        (tmp_path.stat().st_dev, tmp_path.stat().st_ino),
        (
            (tmp_path / "new-parent").stat().st_dev,
            (tmp_path / "new-parent").stat().st_ino,
        ),
    }
    assert expected_parents.issubset(set(calls))


def test_fsync_tree_rejects_same_device_nested_bind_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.durability as durability

    root = tmp_path / "candidate"
    root.mkdir()
    nested = root / "nested-mount"
    nested.mkdir()
    (nested / "outside-data").write_text("preserve")

    def mount_id(fd: int) -> int:
        target = os.readlink(f"/proc/self/fd/{fd}")
        return 2 if target.endswith("/nested-mount") else 1

    monkeypatch.setattr(durability, "mount_id_for_fd", mount_id)
    with pytest.raises(DurabilityError, match="nested mount boundary"):
        durability.fsync_tree(root)


def test_open_directory_nofollow_closes_child_fd_when_parent_fsync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.durability as durability

    real_open = durability.os.open
    real_fsync = durability.os.fsync
    opened = []
    fsync_calls = 0

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened.append(fd)
        return fd

    def fail_second_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls == 2:
            raise OSError("simulated parent directory fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(durability.os, "open", tracking_open)
    monkeypatch.setattr(durability.os, "fsync", fail_second_fsync)
    with pytest.raises(OSError, match="parent directory fsync"):
        durability.open_directory_nofollow(tmp_path / "child")

    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)



def test_validate_tree_checks_safety_without_fsyncing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import iphone_backup.durability as durability

    root = tmp_path / "committed-anchor"
    (root / "nested").mkdir(parents=True)
    (root / "one").write_bytes(b"payload-one")
    (root / "nested" / "two").write_bytes(b"payload-two")

    def unexpected_fsync(fd: int) -> None:
        raise AssertionError("read-only validation must not fsync committed payloads")

    monkeypatch.setattr(durability.os, "fsync", unexpected_fsync)
    assert durability.validate_tree(root) == 2


def test_validate_tree_rejects_hardlinks_without_writing(tmp_path: Path) -> None:
    from iphone_backup.durability import validate_tree

    root = tmp_path / "committed-anchor"
    root.mkdir()
    payload = root / "payload"
    payload.write_bytes(b"payload")
    os.link(payload, root / "second-name")

    with pytest.raises(DurabilityError, match="hard-linked file"):
        validate_tree(root)

from pathlib import Path

import pytest

from iphone_backup.locking import ExclusiveRunLock, LockBusyError, LockError


def test_runner_lock_excludes_a_second_owner(tmp_path: Path) -> None:
    path = tmp_path / "run.lock"
    with ExclusiveRunLock(path):
        second = ExclusiveRunLock(path)
        with pytest.raises(LockBusyError, match="another backup operation"):
            second.acquire()
    with ExclusiveRunLock(path):
        pass


def test_lock_symlink_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("")
    lock_path = tmp_path / "run.lock"
    lock_path.symlink_to(target)
    with pytest.raises(LockError, match="cannot open runner lock safely"):
        ExclusiveRunLock(lock_path).acquire()



def test_lock_rejects_path_replacement_during_acquisition(tmp_path: Path, monkeypatch) -> None:
    import iphone_backup.locking as locking_module

    path = tmp_path / "run.lock"
    original_flock = locking_module.fcntl.flock

    def replace_after_lock(fd, operation):
        original_flock(fd, operation)
        if operation & locking_module.fcntl.LOCK_EX:
            path.unlink()
            path.write_text("replacement")

    monkeypatch.setattr(locking_module.fcntl, "flock", replace_after_lock)
    with pytest.raises(LockError, match="path changed while acquiring"):
        ExclusiveRunLock(path).acquire()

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
    with pytest.raises(LockError, match="cannot safely open runner lock"):
        ExclusiveRunLock(lock_path).acquire()

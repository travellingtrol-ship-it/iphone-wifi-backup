import ctypes
import errno

import pytest

from iphone_backup import generation, storage
from iphone_backup.generation import GenerationError
from iphone_backup.storage import StorageOperationError


@pytest.mark.parametrize("error_number", [errno.EINVAL, errno.ENOSYS])
def test_storage_renameat2_unsupported_is_a_clear_error(monkeypatch: pytest.MonkeyPatch, error_number: int) -> None:
    def unsupported(*_args):
        ctypes.set_errno(error_number)
        return -1
    monkeypatch.setattr(storage, "_RENAMEAT2", unsupported)
    with pytest.raises(StorageOperationError, match="safe renameat2"):
        storage._rename_noreplace(1, "source", 1, "destination")


@pytest.mark.parametrize("error_number", [errno.EINVAL, errno.ENOSYS])
def test_generation_renameat2_unsupported_is_a_clear_error(monkeypatch: pytest.MonkeyPatch, error_number: int) -> None:
    def unsupported(*_args):
        ctypes.set_errno(error_number)
        return -1
    monkeypatch.setattr(generation, "_RENAMEAT2", unsupported)
    with pytest.raises(GenerationError, match="safe renameat2"):
        generation._rename_noreplace(1, "source", "destination")

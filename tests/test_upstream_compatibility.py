"""Compatibility checks for the exact upstream libraries used by production code."""
from __future__ import annotations

import inspect
from importlib.metadata import version

from packaging.version import Version
from pyiosbackup.backup import Backup
from pyiosbackup.keybag import Keybag
from pyiosbackup.manifest_dbs.mbdb import ManifestDbMbdb
from pyiosbackup.manifest_dbs.sqlite3 import ManifestDbSqlite3
from pyiosbackup.manifest_plist import ManifestPlist
from pymobiledevice3.cli.backup import cli as backup_cli
from pymobiledevice3.lockdown import get_mobdev2_lockdowns
from typer.main import get_command


def test_pinned_pyiosbackup_interfaces_import_and_support_manifest_adapter() -> None:
    assert callable(Backup)
    assert callable(Keybag.from_manifest)
    assert callable(ManifestDbMbdb.from_path)
    assert callable(ManifestPlist.from_path)
    # The SQLite adapter currently uses these internals. Keep that dependency
    # explicit and fail CI immediately if the pinned upstream interface changes.
    assert callable(ManifestDbSqlite3)
    assert hasattr(ManifestDbSqlite3, "__new__")
    assert Version("0.2.4") == Version(version("pyiosbackup"))


def test_pymobiledevice3_wifi_discovery_signature_is_compatible() -> None:
    parameters = inspect.signature(get_mobdev2_lockdowns).parameters
    assert "only_paired" in parameters
    assert "timeout" in parameters


def test_pymobiledevice3_backup_command_exposes_required_options() -> None:
    command_group = get_command(backup_cli)
    backup_command = command_group.get_command(None, "backup")
    assert backup_command is not None
    option_names = {parameter.name for parameter in backup_command.params}
    assert {"full", "mobdev2", "mobdev2_host", "udid"} <= option_names

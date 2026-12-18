"""Compatibility checks for the exact upstream libraries used by production code."""
from __future__ import annotations

import inspect
import tomllib
from importlib.metadata import version
from pathlib import Path

from packaging.version import Version
from pyiosbackup.backup import Backup
from pyiosbackup.keybag import Keybag
from pyiosbackup.manifest_dbs.mbdb import ManifestDbMbdb
from pyiosbackup.manifest_dbs.sqlite3 import ManifestDbSqlite3
from pyiosbackup.manifest_plist import ManifestPlist
from pymobiledevice3.cli.backup import cli as backup_cli
from pymobiledevice3.lockdown import get_mobdev2_lockdowns
from typer.main import get_command


def _project_metadata() -> dict:
    project_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    return tomllib.loads(project_path.read_text(encoding="utf-8"))["project"]


def test_pinned_pyiosbackup_interfaces_import_and_support_manifest_adapter() -> None:
    assert callable(Backup)
    assert callable(Keybag.from_manifest)
    assert callable(ManifestDbMbdb.from_path)
    assert callable(ManifestPlist.from_path)
    # The SQLite adapter currently uses these internals. Keep that dependency
    # explicit and fail CI immediately if the pinned upstream interface changes.
    assert callable(ManifestDbSqlite3)
    assert hasattr(ManifestDbSqlite3, "__new__")
    pyiosbackup_pin = next(
        requirement for requirement in _project_metadata()["dependencies"]
        if requirement.startswith("pyiosbackup==")
    )
    assert Version(pyiosbackup_pin.split("==", 1)[1]) == Version(version("pyiosbackup"))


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



def test_project_declares_the_test_extra_used_by_ci() -> None:
    assert "test" in _project_metadata()["optional-dependencies"]

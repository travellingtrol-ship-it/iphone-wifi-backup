"""Compatibility checks for the exact upstream libraries used by production code."""
from __future__ import annotations

import inspect
import tomllib
from importlib.metadata import version
from pathlib import Path

from packaging.version import Version
from bpylist2 import archiver
from pyiosbackup.backup import Backup
from pyiosbackup.keybag import Keybag
from pyiosbackup.manifest_dbs.mbdb import ManifestDbMbdb
from pyiosbackup.manifest_dbs.manifest_db_interface import ManifestDb
from pyiosbackup.manifest_plist import ManifestPlist
from pymobiledevice3.cli.backup import cli as backup_cli
from pymobiledevice3.lockdown import get_mobdev2_lockdowns
from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
from typer.main import get_command


def _project_metadata() -> dict:
    project_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    return tomllib.loads(project_path.read_text(encoding="utf-8"))["project"]


def test_pinned_pyiosbackup_interfaces_import_and_support_manifest_adapter() -> None:
    assert callable(Backup)
    assert callable(Keybag.from_manifest)
    assert callable(ManifestDbMbdb.from_path)
    assert callable(ManifestPlist.from_path)
    assert callable(ManifestDb)
    assert callable(ManifestDb.get_all_entries)
    assert callable(archiver.unarchive)
    backup_parameters = inspect.signature(Backup).parameters
    assert {"backup_path", "manifest_db", "manifest_plist", "status", "info", "keybag"} <= set(backup_parameters)
    dependencies = _project_metadata()["dependencies"]
    pyiosbackup_pin = next(requirement for requirement in dependencies if requirement.startswith("pyiosbackup=="))
    bpylist2_pin = next(requirement for requirement in dependencies if requirement.startswith("bpylist2=="))
    assert Version(pyiosbackup_pin.split("==", 1)[1]) == Version(version("pyiosbackup"))
    assert Version(bpylist2_pin.split("==", 1)[1]) == Version(version("bpylist2"))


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



def test_runtime_and_test_locks_pin_every_installed_dependency() -> None:
    root = Path(__file__).resolve().parents[1]
    for lock_name in ("requirements-runtime.lock", "requirements-test.lock"):
        lock_path = root / lock_name
        assert lock_path.is_file()
        for raw in lock_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            assert line.count("==") == 1, f"{lock_name} contains an unpinned dependency: {line}"
            package, expected = line.split("==", 1)
            assert version(package) == expected



def test_pinned_mobilebackup2_restore_api_matches_restore_workflow() -> None:
    parameters = inspect.signature(Mobilebackup2Service.restore).parameters
    assert {"copy", "settings", "reboot", "remove", "skip_apps"} <= set(parameters)

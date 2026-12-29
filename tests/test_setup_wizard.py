from pathlib import Path
from datetime import datetime, timezone

import pytest

from iphone_backup.config import BackupConfig
from iphone_backup.setup_wizard import (
    MountCandidate,
    PhoneCandidate,
    SetupWizardError,
    enumerate_mounted_filesystems,
    render_config_toml,
    run_setup,
    sanitize_phone_name,
    write_config_atomic,
)
import iphone_backup.setup_wizard as wizard_module


def test_sanitize_phone_name_normal_and_fallback() -> None:
    assert sanitize_phone_name("Anna's iPhone", "00008101-000A1B2C3D4E5F60") == "Anna-s-iPhone-00008101-000A1B2C3D4E5F60"
    assert sanitize_phone_name("", "00008101-000A1B2C3D4E5F60") == "iPhone-00008101-000A1B2C3D4E5F60"
    assert sanitize_phone_name("  /// ", "ABCDEF12") == "iPhone-ABCDEF12"


def test_rendered_config_round_trips_through_backup_config_load(tmp_path: Path) -> None:
    text = render_config_toml(
        udid="00008101-000A1B2C3D4E5F60",
        filesystem_uuid="11111111-2222-4333-8444-555555555555",
        mountpoint=Path("/mnt/ssd"),
        backup_root=Path("/mnt/ssd/iphone_backup/wifi/iPhone-Test"),
        state_directory=Path("/home/u/.local/state/iphone-backup/iPhone-Test"),
        lock_path=Path("/home/u/.local/state/iphone-backup/iPhone-Test/runner.lock"),
        pymobiledevice3="/home/u/iphone-verify-env/bin/pymobiledevice3",
        secret_tool="/usr/bin/secret-tool",
        keyring_service="iphone-backup",
        timezone_name="Europe/Brussels",
        backup_interval_days=5,
        full_interval_months=3,
    )
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    config = BackupConfig.load(path)
    assert config.device_udid == "00008101-000A1B2C3D4E5F60"
    assert str(config.backup_root) == "/mnt/ssd/iphone_backup/wifi/iPhone-Test"
    assert config.backup_interval_days == 5
    assert config.full_interval_months == 3


def test_write_config_atomic_refuses_existing_without_force(tmp_path: Path) -> None:
    def valid(interval: int) -> str:
        return render_config_toml(
            udid="00008101-000A1B2C3D4E5F60",
            filesystem_uuid="11111111-2222-4333-8444-555555555555",
            mountpoint=Path("/mnt/ssd"),
            backup_root=Path("/mnt/ssd/iphone_backup/wifi/iPhone-Test"),
            state_directory=Path("/home/u/.local/state/iphone-backup/iPhone-Test"),
            lock_path=Path("/home/u/.local/state/iphone-backup/iPhone-Test/runner.lock"),
            pymobiledevice3="/home/u/iphone-verify-env/bin/pymobiledevice3",
            secret_tool="/usr/bin/secret-tool",
            keyring_service="iphone-backup",
            timezone_name="Europe/Brussels",
            backup_interval_days=interval,
            full_interval_months=3,
        )

    path = tmp_path / "phones" / "phone.toml"
    write_config_atomic(path, valid(5), force=False)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(SetupWizardError, match="already exists"):
        write_config_atomic(path, valid(7), force=False)
    assert path.read_text(encoding="utf-8") == before
    write_config_atomic(path, valid(7), force=True)
    assert path.read_text(encoding="utf-8") == valid(7)
    assert [p.name for p in path.parent.iterdir()] == ["phone.toml"]


def test_enumerate_mounted_filesystems_filters_pseudo_and_requires_uuid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 0 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
        "2 0 0:5 / /proc rw - proc proc rw\n"
        "3 0 0:6 / /tmp rw - tmpfs tmpfs rw\n"
        "4 0 8:17 / /mnt/ssd rw - ext4 /dev/sdb1 rw\n"
        "5 0 0:7 / /var/lib/docker rw - overlay overlay rw\n"
        "6 0 8:33 / /mnt/readonly ro - ext4 /dev/sdc1 ro\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        wizard_module,
        "_uuid_by_device",
        lambda: {
            (8, 1): "root-uuid",
            (8, 17): "11111111-2222-4333-8444-555555555555",
            (8, 33): "readonly-uuid",
        },
    )
    monkeypatch.setattr(wizard_module.os, "access", lambda *_args: True)
    monkeypatch.setattr(
        wizard_module.shutil,
        "disk_usage",
        lambda *_args: type("Usage", (), {"free": 200 * 1024**3})(),
    )
    found = enumerate_mounted_filesystems(mountinfo)
    assert [str(m.mountpoint) for m in found] == ["/mnt/ssd"]
    assert found[0].filesystem_uuid == "11111111-2222-4333-8444-555555555555"
    assert found[0].fstype == "ext4"


def test_run_setup_creates_per_phone_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mountpoint = tmp_path / "ssd"
    mountpoint.mkdir()
    phones = [
        PhoneCandidate("00008101-000A1B2C3D4E5F60", "Anna's iPhone", "17.0"),
        PhoneCandidate("00008101-000A1B2C3D4E5F61", "Work iPhone", "16.6"),
    ]
    mounts = [MountCandidate(mountpoint, "ext4", "11111111-2222-4333-8444-555555555555", "ssd", 200 * 1024**3)]
    monkeypatch.setattr(wizard_module, "enumerate_paired_phones", lambda timeout_seconds=8.0: phones)
    monkeypatch.setattr(wizard_module, "enumerate_mounted_filesystems", lambda *a, **k: mounts)
    answers = iter(["1", "1", "", "", "", "", "", "5", "3"])
    written = []

    def fake_input(prompt: str) -> str:
        try:
            return next(answers)
        except StopIteration:
            raise AssertionError(f"unexpected prompt: {prompt}")

    config_dir = tmp_path / "phones"
    path = run_setup(
        config_dir=config_dir,
        force=False,
        input_func=fake_input,
        print_func=lambda *a, **k: None,
    )
    assert path == config_dir / "Anna-s-iPhone-00008101-000A1B2C3D4E5F60.toml"
    config = BackupConfig.load(path)
    assert config.device_udid == "00008101-000A1B2C3D4E5F60"
    assert config.backup_root == mountpoint / "iphone_backup" / "wifi" / "Anna-s-iPhone-00008101-000A1B2C3D4E5F60"
    assert config.filesystem_uuid == "11111111-2222-4333-8444-555555555555"


def test_run_setup_refuses_nonempty_backup_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mountpoint = tmp_path / "ssd"
    mountpoint.mkdir()
    existing = mountpoint / "iphone_backup" / "wifi" / "Anna-s-iPhone-00008101-000A1B2C3D4E5F60"
    existing.mkdir(parents=True)
    (existing / "old.bin").write_bytes(b"x")
    phones = [PhoneCandidate("00008101-000A1B2C3D4E5F60", "Anna's iPhone", "17.0")]
    mounts = [MountCandidate(mountpoint, "ext4", "11111111-2222-4333-8444-555555555555", "ssd", 200 * 1024**3)]
    monkeypatch.setattr(wizard_module, "enumerate_paired_phones", lambda timeout_seconds=8.0: phones)
    monkeypatch.setattr(wizard_module, "enumerate_mounted_filesystems", lambda *a, **k: mounts)
    answers = iter(["1", "1", ""])

    def fake_input(prompt: str) -> str:
        try:
            return next(answers)
        except StopIteration:
            raise AssertionError(f"unexpected prompt: {prompt}")

    with pytest.raises(SetupWizardError, match="not empty"):
        run_setup(
            config_dir=tmp_path / "phones",
            force=False,
            input_func=fake_input,
            print_func=lambda *a, **k: None,
        )


def test_two_phones_with_same_name_get_distinct_folders() -> None:
    a = sanitize_phone_name("iPhone", "00008101-000A1B2C3D4E5F60")
    b = sanitize_phone_name("iPhone", "11111111-2222-4333-8444-555555555555")
    assert a != b
    assert a == "iPhone-00008101-000A1B2C3D4E5F60"
    assert b == "iPhone-11111111-2222-4333-8444-555555555555"


def test_sanitize_phone_name_udid_fallback_has_no_separators() -> None:
    value = sanitize_phone_name("", "/../evil/udid/0000")
    assert "/" not in value
    assert ".." not in value


def test_write_config_atomic_keeps_old_config_when_new_is_invalid(tmp_path: Path) -> None:
    path = tmp_path / "phone.toml"
    valid = render_config_toml(
        udid="00008101-000A1B2C3D4E5F60",
        filesystem_uuid="11111111-2222-4333-8444-555555555555",
        mountpoint=Path("/mnt/ssd"),
        backup_root=Path("/mnt/ssd/iphone_backup/wifi/iPhone-Test"),
        state_directory=Path("/home/u/.local/state/iphone-backup/iPhone-Test"),
        lock_path=Path("/home/u/.local/state/iphone-backup/iPhone-Test/runner.lock"),
        pymobiledevice3="/home/u/iphone-verify-env/bin/pymobiledevice3",
        secret_tool="/usr/bin/secret-tool",
        keyring_service="iphone-backup",
        timezone_name="Europe/Brussels",
        backup_interval_days=5,
        full_interval_months=3,
    )
    write_config_atomic(path, valid, force=False)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(SetupWizardError, match="candidate config failed validation"):
        write_config_atomic(path, "not valid toml = =", force=True)
    assert path.read_text(encoding="utf-8") == before

def test_run_setup_refuses_backup_root_equal_to_mountpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mountpoint = tmp_path / "ssd"
    mountpoint.mkdir()
    phones = [PhoneCandidate("00008101-000A1B2C3D4E5F60", "Anna's iPhone", "17.0")]
    mounts = [MountCandidate(mountpoint, "ext4", "11111111-2222-4333-8444-555555555555", "ssd", 200 * 1024**3)]
    monkeypatch.setattr(wizard_module, "enumerate_paired_phones", lambda timeout_seconds=8.0: phones)
    monkeypatch.setattr(wizard_module, "enumerate_mounted_filesystems", lambda *a, **k: mounts)
    answers = iter(["1", "1", str(mountpoint)])
    def fake_input(prompt: str) -> str:
        try:
            return next(answers)
        except StopIteration:
            raise AssertionError(f"unexpected prompt: {prompt}")
    with pytest.raises(SetupWizardError, match="not the mountpoint itself"):
        run_setup(config_dir=tmp_path / "phones", force=False, input_func=fake_input, print_func=lambda *a, **k: None)
def test_run_setup_rejects_nonpositive_interval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mountpoint = tmp_path / "ssd"
    mountpoint.mkdir()
    phones = [PhoneCandidate("00008101-000A1B2C3D4E5F60", "Anna's iPhone", "17.0")]
    mounts = [MountCandidate(mountpoint, "ext4", "11111111-2222-4333-8444-555555555555", "ssd", 200 * 1024**3)]
    monkeypatch.setattr(wizard_module, "enumerate_paired_phones", lambda timeout_seconds=8.0: phones)
    monkeypatch.setattr(wizard_module, "enumerate_mounted_filesystems", lambda *a, **k: mounts)
    answers = iter(["1", "1", "", "", "", "", "", "0", "3"])
    def fake_input(prompt: str) -> str:
        try:
            return next(answers)
        except StopIteration:
            raise AssertionError(f"unexpected prompt: {prompt}")
    with pytest.raises(SetupWizardError, match="positive integers"):
        run_setup(config_dir=tmp_path / "phones", force=False, input_func=fake_input, print_func=lambda *a, **k: None)

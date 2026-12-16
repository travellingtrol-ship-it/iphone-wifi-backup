from pathlib import Path

import pytest

from iphone_backup.config import BackupConfig, ConfigurationError


def config_text(tmp_path: Path) -> str:
    mount = tmp_path / "external"
    return f'''
[device]
udid = "00008150-000A23663C80201C"

[storage]
filesystem_uuid = "0e7cdf2f-0092-4493-a019-46137f0fc84c"
mountpoint = "{mount}"
backup_root = "{mount}/iPhone-Backups"

[paths]
state_directory = "{tmp_path}/internal/state"
lock_path = "{tmp_path}/internal/state/runner.lock"

[tools]
pymobiledevice3 = "{tmp_path}/bin/pymobiledevice3"

[schedule]
timezone = "Europe/Brussels"
'''


def test_config_loads_paths_and_threshold_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path))
    config = BackupConfig.load(path)
    assert config.device_udid == "00008150-000A23663C80201C"
    assert config.min_free_bytes == 50 * 1024**3
    assert config.alert_free_bytes == 100 * 1024**3
    assert config.timezone_name == "Europe/Brussels"
    assert config.state_directory == tmp_path / "internal" / "state"


def test_config_rejects_state_on_external_backup_disk(tmp_path: Path) -> None:
    text = config_text(tmp_path).replace(
        f'state_directory = "{tmp_path}/internal/state"',
        f'state_directory = "{tmp_path}/external/state"',
    ).replace(
        f'lock_path = "{tmp_path}/internal/state/runner.lock"',
        f'lock_path = "{tmp_path}/external/state/runner.lock"',
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="internal disk"):
        BackupConfig.load(path)


def test_config_rejects_unknown_key(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path).replace(
        'udid = "00008150-000A23663C80201C"',
        'udid = "00008150-000A23663C80201C"\nextra = true',
    ))
    with pytest.raises(ConfigurationError, match="unknown"):
        BackupConfig.load(path)


def test_config_requires_email_sender_and_recipient_together(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path) + '\n[notifications]\nemail_sender = "a@example.test"\n')
    with pytest.raises(ConfigurationError, match="configured together"):
        BackupConfig.load(path)

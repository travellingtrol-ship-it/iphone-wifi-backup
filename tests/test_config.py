from pathlib import Path

import pytest

from iphone_backup.config import BackupConfig, ConfigurationError


def config_text(tmp_path: Path) -> str:
    mount = tmp_path / "external"
    return f'''
[device]
udid = "00000000000000000000000000000000"

[storage]
filesystem_uuid = "11111111-2222-4333-8444-555555555555"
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
    assert config.device_udid == "00000000000000000000000000000000"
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
        'udid = "00000000000000000000000000000000"',
        'udid = "00000000000000000000000000000000"\nextra = true',
    ))
    with pytest.raises(ConfigurationError, match="unknown"):
        BackupConfig.load(path)


def test_config_requires_email_sender_and_recipient_together(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path) + '\n[notifications]\nemail_sender = "a@example.test"\n')
    with pytest.raises(ConfigurationError, match="configured together"):
        BackupConfig.load(path)


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        ('min_free_gib = "fifty"', "min_free_gib"),
        ('backup_timeout_seconds = "forever"', "backup_timeout_seconds"),
        ('discovery_timeout_seconds = "soon"', "discovery_timeout_seconds"),
        ('space_check_interval_seconds = nan', "space_check_interval_seconds"),
    ],
)
def test_config_reports_malformed_numeric_values(
    tmp_path: Path, replacement: str, message: str
) -> None:
    text = config_text(tmp_path)
    if replacement.startswith("min_free_gib"):
        text = text.replace("[storage]", "[storage]\n" + replacement)
    else:
        text = text.replace("[schedule]", "[schedule]\n" + replacement)
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match=message):
        BackupConfig.load(path)


def test_config_rejects_ntfy_topic_with_path_separator(tmp_path: Path) -> None:
    text = config_text(tmp_path) + '''
[notifications]
sendmail = "/usr/bin/msmtp"
email_sender = "backup@example.test"
email_recipient = "owner@example.test"
ntfy_server = "https://ntfy.example.test"
ntfy_topic = "private/topic"
'''
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="letters, digits"):
        BackupConfig.load(path)


@pytest.mark.parametrize(
    "server",
    ["https://ntfy.example.test/path", "https://ntfy.example.test/?redirect=evil", "https://user:pass@ntfy.example.test"],
)
def test_config_rejects_ntfy_server_values_that_are_not_plain_origins(
    tmp_path: Path, server: str
) -> None:
    text = config_text(tmp_path) + f'''
[notifications]
sendmail = "/usr/bin/msmtp"
email_sender = "backup@example.test"
email_recipient = "owner@example.test"
ntfy_server = "{server}"
ntfy_topic = "private-topic"
'''
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="HTTPS URL"):
        BackupConfig.load(path)


def test_config_rejects_malformed_ntfy_ipv6_url(tmp_path: Path) -> None:
    text = config_text(tmp_path) + '''
[notifications]
sendmail = "/usr/bin/msmtp"
email_sender = "backup@example.test"
email_recipient = "owner@example.test"
ntfy_server = "https://[invalid"
ntfy_topic = "private-topic"
'''
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="server is malformed"):
        BackupConfig.load(path)


def test_config_requires_absolute_secret_tool_path(tmp_path: Path) -> None:
    text = config_text(tmp_path).replace(
        f'pymobiledevice3 = "{tmp_path}/bin/pymobiledevice3"',
        f'pymobiledevice3 = "{tmp_path}/bin/pymobiledevice3"\nsecret_tool = "secret-tool"',
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="secret_tool must be an absolute path"):
        BackupConfig.load(path)


@pytest.mark.parametrize("port", ["bad-port", "0", "65536"])
def test_config_rejects_invalid_ntfy_ports(tmp_path: Path, port: str) -> None:
    text = config_text(tmp_path) + f'''
[notifications]
sendmail = "/usr/bin/msmtp"
email_sender = "backup@example.test"
email_recipient = "owner@example.test"
ntfy_server = "https://ntfy.example.test:{port}"
ntfy_topic = "private-topic"
'''
    path = tmp_path / "config.toml"
    path.write_text(text)
    expected = "server is malformed" if port == "bad-port" else "invalid port"
    with pytest.raises(ConfigurationError, match=expected):
        BackupConfig.load(path)


def test_config_rejects_state_directory_symlink_into_external_ssd(tmp_path: Path) -> None:
    mount = tmp_path / "external"
    mount.mkdir()
    (mount / "state").mkdir()
    internal = tmp_path / "internal"
    internal.mkdir()
    (internal / "state").symlink_to(mount / "state", target_is_directory=True)
    text = config_text(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="internal disk"):
        BackupConfig.load(path)


@pytest.mark.parametrize(
    "lock_suffix",
    ["", "/state.json", "/state.json.lock", "/runner.log", "/pymobiledevice3.log", "/pymobiledevice3.log.1", "/pymobiledevice3.log.rotate", "/settings-audit", "/nested/runner.lock"],
)
def test_config_rejects_lock_path_collisions_and_nested_paths(
    tmp_path: Path, lock_suffix: str
) -> None:
    text = config_text(tmp_path).replace(
        f'lock_path = "{tmp_path}/internal/state/runner.lock"',
        f'lock_path = "{tmp_path}/internal/state{lock_suffix}"',
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="dedicated file"):
        BackupConfig.load(path)


def test_config_rejects_relative_paths_before_canonicalization(tmp_path: Path) -> None:
    text = config_text(tmp_path).replace(
        f'mountpoint = "{tmp_path}/external"',
        'mountpoint = "external"',
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="mountpoint must be an absolute path"):
        BackupConfig.load(path)



def test_config_accepts_custom_backup_and_full_intervals(tmp_path: Path) -> None:
    text = config_text(tmp_path).replace(
        '[schedule]\ntimezone = "Europe/Brussels"',
        '[schedule]\ntimezone = "Europe/Brussels"\nbackup_interval_days = 1\nfull_interval_months = 6',
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    config = BackupConfig.load(path)
    assert config.backup_interval_days == 1
    assert config.full_interval_months == 6


def test_config_rejects_lock_path_collision_with_alert_quota_file(tmp_path: Path) -> None:
    text = config_text(tmp_path).replace(
        f'lock_path = "{tmp_path}/internal/state/runner.lock"',
        f'lock_path = "{tmp_path}/internal/state/alert-quota.json"',
    )
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="lock_path"):
        BackupConfig.load(path)



def test_config_resolves_isolated_slot_and_coordinator_paths(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path))
    config = BackupConfig.load(path)
    root = tmp_path / "external" / "iPhone-Backups"
    assert config.slot_paths("A") == {
        "backup": root / "A" / "Backup",
        "state": root / "A" / "State",
        "logs": root / "A" / "Logs",
    }
    assert config.slot_paths("B") == {
        "backup": root / "B" / "Backup",
        "state": root / "B" / "State",
        "logs": root / "B" / "Logs",
    }
    assert config.coordinator_directory == root / "Coordinator"
    assert config.coordinator_state_path == root / "Coordinator" / "coordinator.json"
    assert config.coordinator_lock_path == root / "Coordinator" / "run.lock"


def test_config_rejects_unknown_slot_name(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path))
    config = BackupConfig.load(path)
    with pytest.raises(ConfigurationError, match="slot must be A or B"):
        config.slot_paths("C")


@pytest.mark.parametrize(
    "legacy_relative_path",
    [
        "Backup-A",
        "Backup-B",
        "../../internal/state/state.json",
    ],
)
def test_config_refuses_legacy_layout_without_modifying_it(
    tmp_path: Path, legacy_relative_path: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(config_text(tmp_path))
    legacy = (tmp_path / "external" / "iPhone-Backups" / legacy_relative_path).resolve()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("legacy-data-must-remain-untouched")
    before = legacy.read_bytes()

    expected_message = (
        "pre-2b shared state"
        if legacy_relative_path == "../../internal/state/state.json"
        else "legacy layout detected; the old root is untouched; use a fresh root or an explicitly designed manual migration"
    )
    with pytest.raises(ConfigurationError, match=expected_message):
        BackupConfig.load(path)

    assert legacy.read_bytes() == before


def test_config_missing_file_fails_safely(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="cannot read configuration file"):
        BackupConfig.load(tmp_path / "missing.toml")

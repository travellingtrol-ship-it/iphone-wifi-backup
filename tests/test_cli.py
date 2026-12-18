import json

import pytest
from pathlib import Path

import iphone_backup.cli as cli_module
from iphone_backup.config import BackupConfig, NotificationConfig
from iphone_backup.storage import StorageOperationError


def make_config(tmp_path: Path) -> BackupConfig:
    mount = tmp_path / "external"
    mount.mkdir()
    state = tmp_path / "internal" / "state"
    return BackupConfig(
        device_udid="00000000000000000000000000000000",
        filesystem_uuid="11111111-2222-4333-8444-555555555555",
        storage_mountpoint=mount,
        backup_root=mount / "iPhone-Backups",
        state_directory=state,
        lock_path=state / "runner.lock",
        pymobiledevice3=tmp_path / "bin" / "pymobiledevice3",
        secret_tool="/usr/bin/secret-tool",
        keyring_service="iphone-backup",
        timezone_name="Europe/Brussels",
        discovery_timeout_seconds=1,
        backup_timeout_seconds=60,
        space_check_interval_seconds=1,
        graceful_stop_seconds=1,
        terminate_seconds=1,
        kill_reap_seconds=1,
        min_free_bytes=50,
        alert_free_bytes=100,
        notifications=NotificationConfig(),
    )


def test_status_reports_unmounted_if_ssd_disappears_during_free_space_check(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config = make_config(tmp_path)

    class ValidGuard:
        def __init__(self, *args):
            pass
        def validate(self):
            return "ext4"

    monkeypatch.setattr(cli_module, "StorageGuard", ValidGuard)
    def vanished(_path):
        raise StorageOperationError("device disappeared")
    monkeypatch.setattr(cli_module, "available_bytes", vanished)

    assert cli_module._status(config) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["storage_mounted"] is False
    assert status["free_bytes"] is None
    assert status["notifications"] == {
        "email_configured": False,
        "iphone_configured": False,
        "all_required_channels_configured": False,
    }


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("settings-audit-pending", 1),
        ("backup-complete:settings-audit-pending", 1),
        ("recovered:settings-audit-pending", 1),
        ("backup-committed-retirement-pending", 1),
        ("needs-operator:ambiguous transaction", 2),
        ("backup-complete:A:full:committed", 0),
        ("recovered:committed", 0),
        ("device-unavailable", 0),
        ("not-due", 0),
        ("unknown-future-status", 1),
    ],
)
def test_runner_result_exit_codes_are_explicit(result: str, expected: int) -> None:
    assert cli_module._run_exit_code(result) == expected


def test_resolve_parser_requires_exact_transaction_confirmation() -> None:
    txid = "11111111-2222-4333-8444-555555555555"
    args = cli_module._parser().parse_args([
        "resolve",
        "--transaction-id", txid,
        "--confirm-transaction-id", txid,
        "--action", "rollback",
    ])
    assert args.command == "resolve"
    assert args.action == "rollback"


def test_resolve_command_rejects_mismatched_confirmation_before_accessing_runner(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config = make_config(tmp_path)
    monkeypatch.setattr(cli_module.BackupConfig, "load", lambda path: config)
    monkeypatch.setattr(
        cli_module, "BackupRunner",
        lambda *args, **kwargs: pytest.fail("runner must not be constructed for mismatched confirmation"),
    )
    result = cli_module.main([
        "--config", str(tmp_path / "config.toml"),
        "resolve",
        "--transaction-id", "11111111-2222-4333-8444-555555555555",
        "--confirm-transaction-id", "22222222-2222-4333-8444-555555555555",
        "--action", "rollback",
    ])
    assert result == 2
    assert "confirmation ID does not match" in capsys.readouterr().out


def test_resolve_parser_accepts_explicit_writer_stop_confirmation() -> None:
    txid = "11111111-2222-4333-8444-555555555555"
    args = cli_module._parser().parse_args([
        "resolve",
        "--transaction-id", txid,
        "--confirm-transaction-id", txid,
        "--action", "confirm-writer-stopped",
    ])
    assert args.action == "confirm-writer-stopped"



def test_pinned_log_handler_rotates_with_directory_fd_relative_renames(tmp_path: Path) -> None:
    state = tmp_path / "internal" / "state"
    handler = cli_module.PinnedRotatingFileHandler(
        state, maxBytes=48, backupCount=2
    )
    logger = __import__("logging").getLogger(f"test-pinned-log-{tmp_path.name}")
    logger.setLevel(__import__("logging").INFO)
    logger.handlers.clear()
    logger.addHandler(handler)
    try:
        for index in range(8):
            logger.info("record-%02d-abcdefghijkl", index)
    finally:
        logger.removeHandler(handler)
        handler.close()

    current = (state / "runner.log").read_text()
    first = (state / "runner.log.1").read_text()
    second = (state / "runner.log.2").read_text()
    assert "record-07" in current and "record-06" in current
    assert "record-05" in first and "record-04" in first
    assert "record-03" in second and "record-02" in second
    assert not (state / "runner.log.3").exists()


def test_pinned_log_handler_refuses_symlinked_active_log(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    target = tmp_path / "outside.log"
    target.write_text("outside")
    (state / "runner.log").symlink_to(target)

    with pytest.raises(OSError):
        cli_module.PinnedRotatingFileHandler(state)

    assert target.read_text() == "outside"

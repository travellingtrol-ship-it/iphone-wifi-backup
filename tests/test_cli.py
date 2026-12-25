import json
from dataclasses import replace

import pytest
from pathlib import Path

import iphone_backup.cli as cli_module
from iphone_backup.config import BackupConfig, NotificationConfig
from iphone_backup.storage import StorageOperationError
from iphone_backup.models import PersistentState
from iphone_backup.state_store import StateStore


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



def test_restore_parser_accepts_optional_generation_identity() -> None:
    args = cli_module._parser().parse_args([
        "restore",
        "--expected-generation-uuid", "11111111-2222-4333-8444-555555555555",
        "--slot", "A",
        "--target-udid", "target-device",
        "--confirm-target-udid", "target-device",
    ])
    assert args.expected_generation_uuid == "11111111-2222-4333-8444-555555555555"


def test_restore_listing_needs_no_generation_uuid(tmp_path: Path, monkeypatch, capsys) -> None:
    config = make_config(tmp_path)
    monkeypatch.setattr(cli_module.BackupConfig, "load", lambda _path: config)
    class FakeVerifier:
        def __init__(self, *args, **kwargs): pass
    class FakeRestorer:
        def __init__(self, *args): pass
        def list_accepted_backups(self): return [{"slot": "A", "accepted": True, "generation_uuid": "11111111-1111-4111-8111-111111111111"}]
        def restore(self, *args, **kwargs): pytest.fail("listing must not restore")
    monkeypatch.setattr(cli_module, "EncryptedBackupVerifier", FakeVerifier)
    monkeypatch.setattr(cli_module, "BackupRestorer", FakeRestorer)
    assert cli_module.main(["--config", str(tmp_path / "config.toml"), "restore"]) == 2
    assert "11111111-1111-4111-8111-111111111111" in capsys.readouterr().out


def test_restore_slot_without_uuid_is_refused(tmp_path: Path, monkeypatch, capsys) -> None:
    config = make_config(tmp_path)
    monkeypatch.setattr(cli_module.BackupConfig, "load", lambda _path: config)
    class FakeVerifier:
        def __init__(self, *args, **kwargs): pass
    class FakeRestorer:
        def __init__(self, *args): pass
        def list_accepted_backups(self): return [{"slot": "A", "accepted": True, "generation_uuid": "11111111-1111-4111-8111-111111111111"}]
        def restore(self, *args, **kwargs): pytest.fail("UUID gate must run before restore")
    monkeypatch.setattr(cli_module, "EncryptedBackupVerifier", FakeVerifier)
    monkeypatch.setattr(cli_module, "BackupRestorer", FakeRestorer)
    result = cli_module.main(["--config", str(tmp_path / "config.toml"), "restore", "--slot", "A",
                              "--target-udid", "target", "--confirm-target-udid", "target",
                              "--confirm-only-backup"])
    assert result == 2
    assert "expected-generation-uuid is required" in capsys.readouterr().out


def test_restore_with_uuid_reaches_restore_path(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    monkeypatch.setattr(cli_module.BackupConfig, "load", lambda _path: config)
    class FakeVerifier:
        def __init__(self, *args, **kwargs): pass
    calls = []
    class FakeRestorer:
        def __init__(self, *args): pass
        def list_accepted_backups(self): return [{"slot": "A", "accepted": True, "generation_uuid": "11111111-1111-4111-8111-111111111111"}]
        def restore(self, *args, **kwargs): calls.append(kwargs)
    monkeypatch.setattr(cli_module, "EncryptedBackupVerifier", FakeVerifier)
    monkeypatch.setattr(cli_module, "BackupRestorer", FakeRestorer)
    result = cli_module.main(["--config", str(tmp_path / "config.toml"), "restore", "--slot", "A",
                              "--expected-generation-uuid", "11111111-1111-4111-8111-111111111111", "--target-udid", "target",
                              "--confirm-target-udid", "target", "--confirm-only-backup"])
    assert result == 0
    assert calls and calls[0]["expected_generation_uuid"] == "11111111-1111-4111-8111-111111111111"


def test_status_stops_reporting_fallback_warning_after_explicit_clear(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config = make_config(tmp_path)

    class ValidGuard:
        def __init__(self, *args):
            pass
        def validate(self):
            return "ext4"

    monkeypatch.setattr(cli_module, "StorageGuard", ValidGuard)
    monkeypatch.setattr(cli_module, "available_bytes", lambda _path: 1024)
    store = StateStore(config.state_directory / "state.json")
    warning = "non-target slot B needs attention: damaged"
    store.save(PersistentState(last_fallback_warning=warning), expected_revision=None)

    assert cli_module._status(config) == 0
    assert json.loads(capsys.readouterr().out)["last_fallback_warning"] == warning

    store.update(lambda state: replace(state, last_fallback_warning=None), clear_fallback_warning=True)
    assert cli_module._status(config) == 0
    assert json.loads(capsys.readouterr().out)["last_fallback_warning"] is None


def test_verify_command_reports_receipt_io_failure_without_traceback(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from iphone_backup.verification import VerificationError

    config = make_config(tmp_path)
    monkeypatch.setattr(cli_module.BackupConfig, "load", lambda _path: config)

    class ValidGuard:
        def __init__(self, *args):
            pass
        def validate(self):
            return "ext4"
        def validate_path_on_mount(self, _path):
            return None

    class FailingVerifier:
        def __init__(self, *args, **kwargs):
            pass
        def verify(self, *args, **kwargs):
            raise VerificationError("backup completion receipt cannot be read")

    monkeypatch.setattr(cli_module, "StorageGuard", ValidGuard)
    monkeypatch.setattr(cli_module, "resolve_device_backup_path", lambda *args: config.backup_root / "Backup-A" / config.device_udid)
    monkeypatch.setattr(cli_module, "EncryptedBackupVerifier", FailingVerifier)

    result = cli_module.main([
        "--config", str(tmp_path / "config.toml"), "verify", "--slot", "A"
    ])
    output = capsys.readouterr().out
    assert result == 1
    assert "Verification failed: backup completion receipt cannot be read" in output
    assert "Traceback" not in output

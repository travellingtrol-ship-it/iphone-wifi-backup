import os
import signal
import subprocess
from pathlib import Path

import pytest

from iphone_backup.backup_tool import (
    _rotate_log_if_needed,
    BackupToolError,
    BackupToolConfig,
    BackupInterruptedError,
    BackupTimeoutError,
    LowSpaceError,
    PymobiledeviceBackupTool,
    build_backup_command,
)


def test_log_rotation_keeps_previous_rotated_file_until_replacement_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import iphone_backup.backup_tool as backup_tool_module

    current = tmp_path / "pymobiledevice3.log"
    rotated = tmp_path / "pymobiledevice3.log.1"
    temporary = tmp_path / "pymobiledevice3.log.rotate"
    current.write_bytes(b"new-current-log")
    rotated.write_bytes(b"previous-rotated-log")
    original_replace = backup_tool_module.os.replace

    def fail_replace(*args, **kwargs):
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(backup_tool_module.os, "replace", fail_replace)
    with pytest.raises(BackupToolError, match="rotate"):
        _rotate_log_if_needed(current, max_bytes=1)
    assert rotated.read_bytes() == b"previous-rotated-log"
    assert temporary.read_bytes() == b"new-current-log"

    monkeypatch.setattr(backup_tool_module.os, "replace", original_replace)
    _rotate_log_if_needed(current, max_bytes=1)
    assert rotated.read_bytes() == b"new-current-log"
    assert not temporary.exists()


def test_battery_probe_time_counts_toward_writer_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from iphone_backup.battery import BatteryState, DeviceBatteryStates

    process = FakeProcess(987655, None)
    clock = [0.0]
    stopped = []
    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", lambda *a, **k: process)
    monkeypatch.setattr("iphone_backup.backup_tool._group_exists", lambda _pid: False)

    def stop(_process, **_kwargs):
        process.returncode = 0

    monkeypatch.setattr("iphone_backup.backup_tool.stop_process_group", stop)

    probe_timeouts = []
    def slow_probe(timeout_seconds):
        probe_timeouts.append(timeout_seconds)
        clock[0] = 61.0
        return DeviceBatteryStates(BatteryState(90, True), BatteryState(90, True))

    config = BackupToolConfig(
        executable=executable(tmp_path),
        device_udid="device-1",
        timeout_seconds=60,
        poll_interval_seconds=1,
        battery_check_interval_seconds=1,
    )
    tool = PymobiledeviceBackupTool(
        config,
        free_space_probe=lambda _path: 200 * 1024**3,
        monotonic=lambda: clock[0],
        sleeper=lambda _seconds: None,
        on_stopped=lambda: stopped.append(True),
        device_battery_probe=slow_probe,
    )
    with pytest.raises(BackupTimeoutError, match="during battery monitoring"):
        tool.run(tmp_path, full=False, storage_mount=tmp_path)
    assert stopped == [True]
    assert probe_timeouts == [15.0]


def test_build_command_uses_host_without_mobdev2_flag(tmp_path: Path) -> None:
    config = BackupToolConfig(
        executable=Path("/opt/venv/bin/pymobiledevice3"),
        device_udid="device-1",
        mobdev2_host="192.0.2.10",
    )
    command = build_backup_command(config, tmp_path / "stage", full=True)
    assert command == [
        "/opt/venv/bin/pymobiledevice3",
        "backup2", "backup",
        "--mobdev2-host", "192.0.2.10",
        "--udid", "device-1",
        "--full",
        str(tmp_path / "stage"),
    ]
    assert "--mobdev2" not in command


def test_build_command_uses_discovery_flag_without_host(tmp_path: Path) -> None:
    config = BackupToolConfig(
        executable=Path("/opt/venv/bin/pymobiledevice3"),
        device_udid="device-1",
    )
    command = build_backup_command(config, tmp_path / "stage", full=False)
    assert "--mobdev2" in command
    assert "--full" not in command
    assert "--mobdev2-host" not in command


class FakeProcess:
    def __init__(self, pid: int, returncode: int | None):
        self.pid = pid
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode


def executable(tmp_path: Path) -> Path:
    path = tmp_path / "pymobiledevice3"
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def test_run_returns_successful_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    process = FakeProcess(987654, 0)
    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", lambda *a, **k: process)
    config = BackupToolConfig(executable=executable(tmp_path), device_udid="device-1")
    lifecycle = []
    tool = PymobiledeviceBackupTool(
        config,
        free_space_probe=lambda path: 200 * 1024**3,
        on_started=lambda pgid: lifecycle.append(("started", pgid)),
        on_stopped=lambda: lifecycle.append(("stopped", None)),
    )
    assert tool.run(tmp_path, full=False, storage_mount=tmp_path) == 0
    assert lifecycle == [("started", process.pid), ("stopped", None)]


def test_low_space_stops_writer_before_returning_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(987655, None)
    signals = []

    def fake_killpg(pgid, sig):
        signals.append(sig)
        if sig == 0:
            if process.returncode is None:
                raise PermissionError()
            raise ProcessLookupError()
        if sig == signal.SIGINT:
            process.returncode = 0

    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", lambda *a, **k: process)
    monkeypatch.setattr("iphone_backup.backup_tool.os.killpg", fake_killpg)
    config = BackupToolConfig(
        executable=executable(tmp_path),
        device_udid="device-1",
        min_free_bytes=50,
    )
    tool = PymobiledeviceBackupTool(config, free_space_probe=lambda path: 10)
    with pytest.raises(LowSpaceError, match="below the configured"):
        tool.run(tmp_path, full=False, storage_mount=tmp_path)
    assert signals[0] == signal.SIGINT


def test_shutdown_escalates_with_bounded_signal_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from iphone_backup.backup_tool import stop_process_group

    process = FakeProcess(987656, None)
    signals = []

    def fake_killpg(pgid, sig):
        signals.append(sig)
        if sig == 0:
            if process.returncode is None:
                raise PermissionError()
            raise ProcessLookupError()
        if sig == signal.SIGKILL:
            process.returncode = -signal.SIGKILL

    monkeypatch.setattr("iphone_backup.backup_tool.os.killpg", fake_killpg)
    result = stop_process_group(
        process,
        graceful_seconds=0.01,
        terminate_seconds=0.01,
        kill_reap_seconds=0.1,
    )
    assert result == -signal.SIGKILL
    assert signals[:3] == [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]
    assert signal.SIGKILL in signals


def test_service_sigterm_runs_bounded_writer_shutdown_and_restores_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(987657, None)
    handlers = {}
    stopped = []

    def fake_signal(signum, handler):
        previous = handlers.get(signum)
        handlers[signum] = handler
        return previous

    def fake_stop(proc, **kwargs):
        stopped.append(proc.pid)
        proc.returncode = 0
        return 0

    def sleeper(seconds):
        handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", lambda *a, **k: process)
    monkeypatch.setattr("iphone_backup.backup_tool.signal.signal", fake_signal)
    monkeypatch.setattr("iphone_backup.backup_tool.stop_process_group", fake_stop)
    monkeypatch.setattr("iphone_backup.backup_tool._group_exists", lambda pgid: False)
    config = BackupToolConfig(executable=executable(tmp_path), device_udid="device-1")
    tool = PymobiledeviceBackupTool(
        config,
        free_space_probe=lambda path: 200 * 1024**3,
        sleeper=sleeper,
    )

    with pytest.raises(BackupInterruptedError, match="signal"):
        tool.run(tmp_path, full=False, storage_mount=tmp_path)
    assert stopped == [process.pid]
    assert handlers[signal.SIGTERM] is not None


def test_sigterm_during_popen_startup_is_applied_as_soon_as_child_is_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(987658, None)
    handlers = {}
    stopped = []

    def fake_signal(signum, handler):
        previous = handlers.get(signum)
        handlers[signum] = handler
        return previous

    def fake_popen(*args, **kwargs):
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        return process

    def fake_stop(proc, **kwargs):
        stopped.append(proc.pid)
        proc.returncode = 0
        return 0

    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", fake_popen)
    monkeypatch.setattr("iphone_backup.backup_tool.signal.signal", fake_signal)
    monkeypatch.setattr("iphone_backup.backup_tool.stop_process_group", fake_stop)
    monkeypatch.setattr("iphone_backup.backup_tool._group_exists", lambda pgid: False)
    config = BackupToolConfig(executable=executable(tmp_path), device_udid="device-1")
    tool = PymobiledeviceBackupTool(config, free_space_probe=lambda path: 200 * 1024**3)

    with pytest.raises(BackupInterruptedError, match="during process startup"):
        tool.run(tmp_path, full=False, storage_mount=tmp_path)

    assert stopped == [process.pid]
    assert process.returncode == 0


def test_sigterm_during_writer_started_callback_is_deferred_until_callback_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(987659, None)
    handlers = {}
    lifecycle = []

    def fake_signal(signum, handler):
        previous = handlers.get(signum)
        handlers[signum] = handler
        return previous

    def fake_stop(proc, **kwargs):
        lifecycle.append(("stop", proc.pid))
        proc.returncode = 0
        return 0

    def on_started(pgid):
        lifecycle.append(("started-enter", pgid))
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        lifecycle.append(("started-exit", pgid))

    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", lambda *a, **k: process)
    monkeypatch.setattr("iphone_backup.backup_tool.signal.signal", fake_signal)
    monkeypatch.setattr("iphone_backup.backup_tool.stop_process_group", fake_stop)
    monkeypatch.setattr("iphone_backup.backup_tool._group_exists", lambda pgid: False)
    config = BackupToolConfig(executable=executable(tmp_path), device_udid="device-1")
    tool = PymobiledeviceBackupTool(
        config,
        free_space_probe=lambda path: 200 * 1024**3,
        on_started=on_started,
        on_stopped=lambda: lifecycle.append(("stopped", None)),
    )

    with pytest.raises(BackupInterruptedError, match="signal"):
        tool.run(tmp_path, full=False, storage_mount=tmp_path)

    assert lifecycle == [
        ("started-enter", process.pid),
        ("started-exit", process.pid),
        ("stop", process.pid),
        ("stopped", None),
    ]


def test_successful_process_exit_after_deadline_is_reported_as_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(987660, 0)
    monkeypatch.setattr("iphone_backup.backup_tool.subprocess.Popen", lambda *a, **k: process)
    monkeypatch.setattr("iphone_backup.backup_tool._group_exists", lambda pgid: False)
    times = iter([0.0, 2.0])
    config = BackupToolConfig(
        executable=executable(tmp_path),
        device_udid="device-1",
        timeout_seconds=1,
    )
    tool = PymobiledeviceBackupTool(
        config,
        free_space_probe=lambda path: 200 * 1024**3,
        monotonic=lambda: next(times),
    )
    with pytest.raises(BackupTimeoutError, match="exceeded 1 seconds"):
        tool.run(tmp_path, full=False, storage_mount=tmp_path)

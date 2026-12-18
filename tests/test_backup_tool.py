import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from iphone_backup.backup_tool import (
    BackupToolConfig,
    BackupToolError,
    BackupInterruptedError,
    BackupTimeoutError,
    LowSpaceError,
    PymobiledeviceBackupTool,
    build_backup_command,
)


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



def _make_output_writer(tmp_path: Path, output: str) -> Path:
    executable = tmp_path / "pymobiledevice3-test"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.stdout.write({output!r})\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('stderr-diagnostic\\n')\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return executable


def _logging_tool(executable: Path, log_directory: Path, *, max_bytes: int = 1024, keep: int = 2):
    return PymobiledeviceBackupTool(
        BackupToolConfig(
            executable=executable,
            device_udid="device-1",
            mobdev2_host="192.0.2.10",
            timeout_seconds=30,
            space_check_interval_seconds=10,
            graceful_stop_seconds=1,
            terminate_seconds=1,
            kill_reap_seconds=2,
            min_free_bytes=1,
            log_directory=log_directory,
            log_max_bytes=max_bytes,
            log_keep=keep,
        ),
        free_space_probe=lambda path: 100 * 1024**3,
    )


def test_backup_tool_captures_stdout_and_stderr_to_private_log(tmp_path: Path) -> None:
    executable = _make_output_writer(tmp_path, "writer diagnostic output\\n")
    tool = _logging_tool(executable, tmp_path / "logs")

    assert tool.run(tmp_path, full=True, storage_mount=tmp_path) == 0
    assert tool.last_log_path is not None
    content = tool.last_log_path.read_text(encoding="utf-8")
    assert "writer diagnostic output" in content
    assert "stderr-diagnostic" in content
    assert tool.last_log_path.stat().st_mode & 0o777 == 0o600


def test_backup_tool_caps_log_size_and_rotates_old_runs(tmp_path: Path) -> None:
    log_directory = tmp_path / "logs"
    log_directory.mkdir()
    for index in range(3):
        (log_directory / f"pymobiledevice3-old-{index}.log").write_text("old", encoding="utf-8")
    executable = _make_output_writer(tmp_path, "x" * 10000)
    tool = _logging_tool(executable, log_directory, max_bytes=1024, keep=2)

    assert tool.run(tmp_path, full=True, storage_mount=tmp_path) == 0
    logs = sorted(log_directory.glob("pymobiledevice3-*.log"))
    assert len(logs) == 2
    assert tool.last_log_path is not None
    assert tool.last_log_path.stat().st_size == 1024


def test_backup_tool_refuses_symlinked_log_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "logs"
    link.symlink_to(outside, target_is_directory=True)
    executable = _make_output_writer(tmp_path, "diagnostic\\n")
    tool = _logging_tool(executable, link)

    with pytest.raises(BackupToolError, match="diagnostic log directory"):
        tool.run(tmp_path, full=True, storage_mount=tmp_path)



@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd support is required")
def test_real_process_group_identity_remains_pinned_until_all_children_exit() -> None:
    from iphone_backup.backup_tool import (
        _group_exists,
        _pin_process_identity,
        stop_process_group,
    )

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    identity_fd = _pin_process_identity(process)
    assert identity_fd is not None
    try:
        result = stop_process_group(
            process,
            graceful_seconds=1.0,
            terminate_seconds=1.0,
            kill_reap_seconds=2.0,
            identity_fd=identity_fd,
        )
        assert result == process.returncode
        assert not _group_exists(process.pid)
    finally:
        os.close(identity_fd)
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2.0)

"""pymobiledevice3 adapter with bounded process-group shutdown and space monitoring."""
from __future__ import annotations

import os
import signal
import subprocess
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .storage import available_bytes


class BackupToolError(RuntimeError):
    """The backup tool failed or could not be started."""


class LowSpaceError(BackupToolError):
    """The SSD crossed the non-negotiable 50 GiB reserve during transfer."""


class BackupTimeoutError(BackupToolError):
    """The backup exceeded its configured wall-clock timeout."""


class ShutdownIncompleteError(BackupToolError):
    """The backup process group could not be proven stopped and reaped."""


class BackupInterruptedError(BackupToolError):
    """The backup was interrupted by a controlled service or operator signal."""


@dataclass(frozen=True)
class BackupToolConfig:
    executable: Path
    device_udid: str
    mobdev2_host: str | None = None
    timeout_seconds: int = 8 * 60 * 60
    poll_interval_seconds: float = 2.0
    space_check_interval_seconds: float = 30.0
    graceful_stop_seconds: float = 30.0
    terminate_seconds: float = 10.0
    kill_reap_seconds: float = 10.0
    min_free_bytes: int = 50 * 1024**3

    def __post_init__(self) -> None:
        if not self.device_udid:
            raise ValueError("device_udid is required")
        if self.timeout_seconds <= 0 or self.poll_interval_seconds <= 0:
            raise ValueError("backup timeout and polling interval must be positive")
        if self.space_check_interval_seconds <= 0:
            raise ValueError("space check interval must be positive")
        if min(self.graceful_stop_seconds, self.terminate_seconds, self.kill_reap_seconds) <= 0:
            raise ValueError("shutdown waits must be positive and bounded")
        if self.min_free_bytes <= 0:
            raise ValueError("minimum free-space reserve must be positive")


def build_backup_command(config: BackupToolConfig, destination_parent: Path, *, full: bool) -> list[str]:
    """Build argv without shell interpolation or credentials."""
    command = [str(config.executable), "backup2", "backup"]
    if config.mobdev2_host:
        command.extend(["--mobdev2-host", config.mobdev2_host])
    else:
        command.append("--mobdev2")
    command.extend(["--udid", config.device_udid])
    if full:
        command.append("--full")
    command.append(str(destination_parent))
    return command


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_exit(process: subprocess.Popen, pgid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        process.poll()
        if process.returncode is not None and not _group_exists(pgid):
            return True
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    process.poll()
    return process.returncode is not None and not _group_exists(pgid)


def stop_process_group(
    process: subprocess.Popen,
    *,
    graceful_seconds: float,
    terminate_seconds: float,
    kill_reap_seconds: float,
) -> int:
    """Escalate SIGINT -> SIGTERM -> SIGKILL with a finite wait at every stage."""
    pgid = process.pid
    if process.poll() is not None and not _group_exists(pgid):
        return process.wait()

    _signal_group(pgid, signal.SIGINT)
    if _wait_for_exit(process, pgid, graceful_seconds):
        return process.wait()

    _signal_group(pgid, signal.SIGTERM)
    if _wait_for_exit(process, pgid, terminate_seconds):
        return process.wait()

    _signal_group(pgid, signal.SIGKILL)
    try:
        process.wait(timeout=kill_reap_seconds)
    except subprocess.TimeoutExpired as exc:
        raise ShutdownIncompleteError("backup process leader did not exit after SIGKILL") from exc
    if _group_exists(pgid):
        deadline = time.monotonic() + kill_reap_seconds
        while time.monotonic() < deadline and _group_exists(pgid):
            time.sleep(0.1)
    if _group_exists(pgid):
        raise ShutdownIncompleteError("backup process group still exists after SIGKILL")
    return process.returncode


class PymobiledeviceBackupTool:
    def __init__(
        self,
        config: BackupToolConfig,
        *,
        free_space_probe: Callable[[Path], int] = available_bytes,
        monotonic: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self.config = config
        self.free_space_probe = free_space_probe
        self.monotonic = monotonic
        self.sleeper = sleeper

    def run(self, destination_parent: Path, *, full: bool, storage_mount: Path) -> int:
        executable = self.config.executable
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise BackupToolError(f"pymobiledevice3 executable is unavailable: {executable}")
        command = build_backup_command(self.config, destination_parent, full=full)

        process = None
        previous_handlers: dict[int, object] = {}
        pending_signal: int | None = None

        def handle_signal(signum, frame):
            nonlocal pending_signal
            # Popen can be interrupted before it returns the child handle. Record
            # cancellation now, then stop/reap the child immediately after it is
            # registered rather than leaving an untracked writer behind.
            if process is None:
                pending_signal = signum
                return
            stop_process_group(
                process,
                graceful_seconds=self.config.graceful_stop_seconds,
                terminate_seconds=self.config.terminate_seconds,
                kill_reap_seconds=self.config.kill_reap_seconds,
            )
            raise BackupInterruptedError(f"backup interrupted by signal {signum}")

        try:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGTERM, signal.SIGINT):
                    previous_handlers[signum] = signal.getsignal(signum)
                    signal.signal(signum, handle_signal)

            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                raise BackupToolError(f"cannot start pymobiledevice3: {exc}") from exc

            if pending_signal is not None:
                stop_process_group(
                    process,
                    graceful_seconds=self.config.graceful_stop_seconds,
                    terminate_seconds=self.config.terminate_seconds,
                    kill_reap_seconds=self.config.kill_reap_seconds,
                )
                raise BackupInterruptedError(
                    f"backup interrupted by signal {pending_signal} during process startup"
                )

            started = self.monotonic()
            next_space_check = started
            while True:
                return_code = process.poll()
                if return_code is not None:
                    if _group_exists(process.pid):
                        stop_process_group(
                            process,
                            graceful_seconds=self.config.graceful_stop_seconds,
                            terminate_seconds=self.config.terminate_seconds,
                            kill_reap_seconds=self.config.kill_reap_seconds,
                        )
                    if return_code != 0:
                        raise BackupToolError(f"pymobiledevice3 exited with status {return_code}")
                    return return_code

                now = self.monotonic()
                if now - started >= self.config.timeout_seconds:
                    stop_process_group(
                        process,
                        graceful_seconds=self.config.graceful_stop_seconds,
                        terminate_seconds=self.config.terminate_seconds,
                        kill_reap_seconds=self.config.kill_reap_seconds,
                    )
                    raise BackupTimeoutError(
                        f"backup exceeded {self.config.timeout_seconds} seconds"
                    )

                if now >= next_space_check:
                    try:
                        free = self.free_space_probe(storage_mount)
                    except Exception as exc:
                        stop_process_group(
                            process,
                            graceful_seconds=self.config.graceful_stop_seconds,
                            terminate_seconds=self.config.terminate_seconds,
                            kill_reap_seconds=self.config.kill_reap_seconds,
                        )
                        raise BackupToolError(f"cannot monitor SSD identity/free space: {exc}") from exc
                    if free < self.config.min_free_bytes:
                        stop_process_group(
                            process,
                            graceful_seconds=self.config.graceful_stop_seconds,
                            terminate_seconds=self.config.terminate_seconds,
                            kill_reap_seconds=self.config.kill_reap_seconds,
                        )
                        raise LowSpaceError(
                            f"backup stopped below the configured {self.config.min_free_bytes / 1024**3:g} GiB reserve ({free} bytes free)"
                        )
                    next_space_check = now + self.config.space_check_interval_seconds
                self.sleeper(self.config.poll_interval_seconds)
        except BaseException:
            if process is not None and (process.poll() is None or _group_exists(process.pid)):
                stop_process_group(
                    process,
                    graceful_seconds=self.config.graceful_stop_seconds,
                    terminate_seconds=self.config.terminate_seconds,
                    kill_reap_seconds=self.config.kill_reap_seconds,
                )
            raise
        finally:
            for signum, previous_handler in previous_handlers.items():
                signal.signal(signum, previous_handler)

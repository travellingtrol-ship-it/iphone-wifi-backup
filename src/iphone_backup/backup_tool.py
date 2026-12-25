"""pymobiledevice3 adapter with bounded process-group shutdown and space monitoring."""
from __future__ import annotations

import os
import logging
import signal
import stat
import subprocess
import time
import threading
from dataclasses import dataclass
from .battery import BatteryReadError, BatteryState, DeviceBatteryStates, device_batteries_floor_ok, read_laptop_battery
from pathlib import Path
from typing import Callable

from .storage import available_bytes


def _rotate_log_if_needed(path: Path, *, max_bytes: int = 5 * 1024 * 1024) -> None:
    """Rotate without deleting the previous .1 until the new .1 is installed."""
    parent_fd = -1
    try:
        parent_fd = os.open(
            path.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        rotated = path.name + ".1"
        temporary = path.name + ".rotate"

        # Finish a prior interrupted rotation first. The current log was renamed
        # to this single-link temporary file before the atomic .1 replacement.
        try:
            pending = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pending = None
        if pending is not None:
            if not stat.S_ISREG(pending.st_mode) or pending.st_nlink != 1:
                raise BackupToolError("temporary pymobiledevice3 log is unsafe")
            try:
                old = os.stat(rotated, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                old = None
            if old is not None and (not stat.S_ISREG(old.st_mode) or old.st_nlink != 1):
                raise BackupToolError("rotated pymobiledevice3 log is unsafe")
            os.replace(temporary, rotated, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)

        try:
            info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BackupToolError("pymobiledevice3 log must be a single-link regular file")
        if info.st_size <= max_bytes:
            return
        try:
            old = os.stat(rotated, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            old = None
        if old is not None and (not stat.S_ISREG(old.st_mode) or old.st_nlink != 1):
            raise BackupToolError("rotated pymobiledevice3 log is unsafe")
        try:
            os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise BackupToolError("temporary pymobiledevice3 log already exists")
        os.rename(path.name, temporary, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        # os.replace atomically swaps the new .1 into place; never unlink the
        # only prior rotated log before the replacement is safely present.
        os.replace(temporary, rotated, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    except BackupToolError:
        raise
    except OSError as exc:
        raise BackupToolError(f"cannot safely rotate pymobiledevice3 log: {exc}") from exc
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)


class BackupToolError(RuntimeError):
    """The backup tool failed or could not be started."""


class LowSpaceError(BackupToolError):
    """The SSD crossed the non-negotiable 50 GiB reserve during transfer."""


class LowBatteryError(BackupToolError):
    """A monitored device fell below its configured battery floor."""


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
    battery_check_interval_seconds: float = 60.0
    battery_probe_timeout_seconds: float = 15.0
    laptop_battery_during_floor_percent: int = 20
    phone_battery_during_floor_percent: int = 20
    log_file: Path | None = None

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
        if self.battery_check_interval_seconds <= 0:
            raise ValueError("battery check interval must be positive")
        if self.battery_probe_timeout_seconds <= 0:
            raise ValueError("battery probe timeout must be positive")
        if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 100 for v in (self.laptop_battery_during_floor_percent, self.phone_battery_during_floor_percent)):
            raise ValueError("battery floors must be integers from 0 to 99")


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
        on_started: Callable[[int], None] | None = None,
        on_stopped: Callable[[], None] | None = None,
        device_battery_probe: Callable[[float], DeviceBatteryStates] | None = None,
    ):
        self.config = config
        self.free_space_probe = free_space_probe
        self.monotonic = monotonic
        self.sleeper = sleeper
        self.on_started = on_started
        self.on_stopped = on_stopped
        self.device_battery_probe = device_battery_probe

    def run(self, destination_parent: Path, *, full: bool, storage_mount: Path) -> int:
        process = None
        previous_handlers: dict[int, object] = {}
        pending_signal: int | None = None
        stopped_notified = False
        log_stream = None

        def notify_stopped() -> None:
            nonlocal stopped_notified
            if stopped_notified:
                return
            if self.on_stopped is not None:
                self.on_stopped()
            stopped_notified = True

        def stop_and_notify() -> None:
            if process is not None and (process.poll() is None or _group_exists(process.pid)):
                stop_process_group(
                    process,
                    graceful_seconds=self.config.graceful_stop_seconds,
                    terminate_seconds=self.config.terminate_seconds,
                    kill_reap_seconds=self.config.kill_reap_seconds,
                )
            notify_stopped()

        try:
            executable = self.config.executable
            if not executable.is_file() or not os.access(executable, os.X_OK):
                notify_stopped()
                raise BackupToolError(f"pymobiledevice3 executable is unavailable: {executable}")
            command = build_backup_command(self.config, destination_parent, full=full)

            def handle_signal(signum, frame):
                # Signal handlers must not re-enter journal callbacks: SIGTERM
                # may interrupt on_started/on_stopped while either holds the
                # state-file flock. Record intent only; the main control flow
                # performs shutdown after the callback releases its lock.
                nonlocal pending_signal
                if pending_signal is None:
                    pending_signal = signum

            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGTERM, signal.SIGINT):
                    previous_handlers[signum] = signal.getsignal(signum)
                    signal.signal(signum, handle_signal)

            try:
                output = subprocess.DEVNULL
                if self.config.log_file is not None:
                    _rotate_log_if_needed(self.config.log_file)
                    log_fd = os.open(self.config.log_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
                    log_stream = os.fdopen(log_fd, "ab", buffering=0)
                    output = log_stream
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True, close_fds=True)
            except OSError as exc:
                notify_stopped()
                raise BackupToolError(f"cannot start pymobiledevice3: {exc}") from exc

            try:
                if self.on_started is not None:
                    self.on_started(process.pid)
            except Exception as exc:
                stop_and_notify()
                raise BackupToolError("cannot persist backup writer process-group identity") from exc

            if pending_signal is not None:
                stop_and_notify()
                raise BackupInterruptedError(
                    f"backup interrupted by signal {pending_signal} during process startup"
                )

            started = self.monotonic()
            next_space_check = started
            next_battery_check = started
            while True:
                if pending_signal is not None:
                    stop_and_notify()
                    raise BackupInterruptedError(
                        f"backup interrupted by signal {pending_signal}"
                    )
                now = self.monotonic()
                if now - started >= self.config.timeout_seconds:
                    stop_and_notify()
                    raise BackupTimeoutError(
                        f"backup exceeded {self.config.timeout_seconds} seconds"
                    )
                return_code = process.poll()
                if return_code is not None:
                    if _group_exists(process.pid):
                        stop_process_group(
                            process,
                            graceful_seconds=self.config.graceful_stop_seconds,
                            terminate_seconds=self.config.terminate_seconds,
                            kill_reap_seconds=self.config.kill_reap_seconds,
                        )
                    notify_stopped()
                    if pending_signal is not None:
                        raise BackupInterruptedError(
                            f"backup interrupted by signal {pending_signal}"
                        )
                    if return_code != 0:
                        raise BackupToolError(f"pymobiledevice3 exited with status {return_code}")
                    return return_code

                if now >= next_space_check:
                    try:
                        free = self.free_space_probe(storage_mount)
                    except Exception as exc:
                        stop_and_notify()
                        raise BackupToolError(f"cannot monitor SSD identity/free space: {exc}") from exc
                    if free < self.config.min_free_bytes:
                        stop_and_notify()
                        raise LowSpaceError(
                            f"backup stopped below the configured {self.config.min_free_bytes / 1024**3:g} GiB reserve ({free} bytes free)"
                        )
                    next_space_check = now + self.config.space_check_interval_seconds
                if self.device_battery_probe is not None and now >= next_battery_check:
                    try:
                        probe_started = self.monotonic()
                        remaining = self.config.timeout_seconds - (probe_started - started)
                        if remaining <= 0:
                            stop_and_notify()
                            raise BackupTimeoutError(
                                f"backup exceeded {self.config.timeout_seconds} seconds before battery monitoring"
                            )
                        # Bound one synchronous poll-loop probe independently of
                        # the overall writer deadline, so reserve/signal/exit checks
                        # cannot be starved by a stalled phone diagnostics connection.
                        probe_timeout = min(
                            remaining,
                            self.config.battery_probe_timeout_seconds,
                            self.config.space_check_interval_seconds,
                        )
                        states = self.device_battery_probe(probe_timeout)
                    except BatteryReadError as exc:
                        logging.getLogger("iphone_backup").warning(
                            "phone battery probe failed during transfer; phone battery is unknown and non-blocking: %s",
                            exc,
                        )
                        states = DeviceBatteryStates(read_laptop_battery(), BatteryState(None, None))
                    except Exception as exc:
                        stop_and_notify()
                        raise BackupToolError(f"cannot monitor device batteries: {exc}") from exc
                    if states is not None and states.laptop.percent is None and states.laptop.charging is None:
                        stop_and_notify()
                        raise BackupToolError("cannot establish laptop battery state during transfer")
                    if states is not None and not device_batteries_floor_ok(states, laptop_floor_percent=self.config.laptop_battery_during_floor_percent, phone_floor_percent=self.config.phone_battery_during_floor_percent):
                        stop_and_notify()
                        raise LowBatteryError(f"backup stopped below the configured battery floor (laptop={states.laptop.percent}% charging={states.laptop.charging}, phone={states.phone.percent}% charging={states.phone.charging})")
                    probe_finished = self.monotonic()
                    if probe_finished - started >= self.config.timeout_seconds:
                        stop_and_notify()
                        raise BackupTimeoutError(
                            f"backup exceeded {self.config.timeout_seconds} seconds during battery monitoring"
                        )
                    next_battery_check = probe_finished + self.config.battery_check_interval_seconds
                remaining = max(0.0, self.config.timeout_seconds - (now - started))
                self.sleeper(min(self.config.poll_interval_seconds, remaining))
        except BaseException:
            # Even on exceptional paths, persist STOPPED only after the process
            # leader is reaped and the complete session process group is gone.
            stop_and_notify()
            raise
        finally:
            for signum, previous_handler in previous_handlers.items():
                signal.signal(signum, previous_handler)
            if log_stream is not None:
                log_stream.close()

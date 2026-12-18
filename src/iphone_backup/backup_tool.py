"""pymobiledevice3 adapter with bounded process-group shutdown and space monitoring."""
from __future__ import annotations

import os
import signal
import stat
import subprocess
import time
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from .durability import DurabilityError, ensure_directory_path_nofollow
from .storage import available_bytes

_POPEN_TYPE = subprocess.Popen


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
    log_directory: Path | None = None
    log_max_bytes: int = 5 * 1024 * 1024
    log_keep: int = 10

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
        if self.log_max_bytes <= 0 or self.log_keep < 1:
            raise ValueError("diagnostic log size and retention must be positive")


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


def _pin_process_identity(
    process: subprocess.Popen,
    *,
    fallback_reap_seconds: float = 10.0,
) -> int | None:
    """Hold a pidfd so a reaped leader's numeric PID cannot be reused as a PGID."""
    if not isinstance(process, _POPEN_TYPE):
        # Lightweight process doubles are used by unit tests.
        return None
    opener = getattr(os, "pidfd_open", None)
    try:
        if opener is None:
            raise OSError("pidfd_open is unavailable")
        return opener(process.pid, 0)
    except OSError as exc:
        # The child has not been polled/reaped yet. Kill its original session
        # while its PID is still reserved by this unreaped child, then reap it.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=fallback_reap_seconds)
        except subprocess.TimeoutExpired as wait_exc:
            raise ShutdownIncompleteError(
                "cannot pin writer identity and the fallback kill did not reap its leader"
            ) from wait_exc
        if _group_exists(process.pid):
            raise ShutdownIncompleteError(
                "cannot pin writer identity and the killed process group still exists"
            ) from exc
        raise BackupToolError(
            "Linux pidfd support is required for safe supervision; the writer was stopped before backup"
        ) from exc


def stop_process_group(
    process: subprocess.Popen,
    *,
    graceful_seconds: float,
    terminate_seconds: float,
    kill_reap_seconds: float,
    identity_fd: int | None = None,
) -> int:
    """Escalate signals with bounded waits while a pidfd pins the process-group identity."""
    owned_identity = identity_fd is None
    if identity_fd is None:
        identity_fd = _pin_process_identity(
            process, fallback_reap_seconds=kill_reap_seconds
        )
    try:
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
    finally:
        if owned_identity and identity_fd is not None:
            os.close(identity_fd)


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
        logger=None,
    ):
        self.config = config
        self.free_space_probe = free_space_probe
        self.monotonic = monotonic
        self.sleeper = sleeper
        self.on_started = on_started
        self.on_stopped = on_stopped
        self.logger = logger
        self.last_log_path: Path | None = None
        self.log_error: str | None = None

    def _prepare_output_log(self) -> int | None:
        directory = self.config.log_directory
        if directory is None:
            return None
        try:
            directory_fd = ensure_directory_path_nofollow(Path(directory))
        except (OSError, DurabilityError) as exc:
            raise BackupToolError("cannot safely create pymobiledevice3 diagnostic log directory") from exc
        try:
            candidates = []
            for name in os.listdir(directory_fd):
                if not (name.startswith("pymobiledevice3-") and name.endswith(".log")):
                    continue
                try:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError as exc:
                    raise BackupToolError("cannot inspect an existing pymobiledevice3 log safely") from exc
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise BackupToolError("existing pymobiledevice3 log is not a single-link regular file")
                candidates.append((info.st_mtime_ns, name))
            candidates.sort(reverse=True)
            for _, name in candidates[max(0, self.config.log_keep - 1):]:
                os.unlink(name, dir_fd=directory_fd)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            name = f"pymobiledevice3-{stamp}-{uuid4().hex[:8]}.log"
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=directory_fd,
            )
            self.last_log_path = Path(directory) / name
            return fd
        finally:
            os.close(directory_fd)

    def _drain_output(self, stream, log_fd: int) -> None:
        written = 0
        failed = False
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if failed or written >= self.config.log_max_bytes:
                    continue
                remaining = self.config.log_max_bytes - written
                view = memoryview(chunk[:remaining])
                while view:
                    try:
                        count = os.write(log_fd, view)
                    except OSError as exc:
                        self.log_error = type(exc).__name__
                        failed = True
                        break
                    if count <= 0:
                        self.log_error = "short-write"
                        failed = True
                        break
                    written += count
                    view = view[count:]
        except Exception as exc:
            self.log_error = type(exc).__name__
            # Keep draining the pipe even if the diagnostic file fails.
            try:
                while stream.read(65536):
                    pass
            except Exception:
                pass
        finally:
            try:
                os.fsync(log_fd)
            except OSError as exc:
                self.log_error = self.log_error or type(exc).__name__
            try:
                os.close(log_fd)
            except OSError:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def run(self, destination_parent: Path, *, full: bool, storage_mount: Path) -> int:
        process = None
        process_identity_fd = None
        log_fd = None
        output_pipe = None
        reader_thread = None
        previous_handlers: dict[int, object] = {}
        pending_signal: int | None = None
        stopped_notified = False

        def join_output() -> None:
            if reader_thread is None:
                return
            reader_thread.join(timeout=self.config.kill_reap_seconds)
            if reader_thread.is_alive():
                if output_pipe is not None:
                    try:
                        output_pipe.close()
                    except Exception:
                        pass
                reader_thread.join(timeout=1.0)
            if reader_thread.is_alive():
                raise ShutdownIncompleteError("pymobiledevice3 output reader did not terminate")

        def notify_stopped() -> None:
            nonlocal stopped_notified
            if stopped_notified:
                return
            join_output()
            if self.log_error and self.logger is not None:
                self.logger.warning("pymobiledevice3 output log is incomplete (%s)", self.log_error)
            if self.last_log_path and self.logger is not None:
                self.logger.info("pymobiledevice3 diagnostic output: %s", self.last_log_path)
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
                    identity_fd=process_identity_fd,
                )
            if reader_thread is None and output_pipe is not None:
                try:
                    output_pipe.close()
                except Exception:
                    pass
            notify_stopped()

        def log_suffix() -> str:
            return f"; diagnostic output: {self.last_log_path}" if self.last_log_path else ""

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

            log_fd = self._prepare_output_log()
            use_pipe = log_fd is not None
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE if use_pipe else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if use_pipe else subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                    bufsize=0,
                )
            except OSError as exc:
                if log_fd is not None:
                    os.close(log_fd)
                    log_fd = None
                notify_stopped()
                raise BackupToolError(f"cannot start pymobiledevice3: {exc}{log_suffix()}") from exc

            process_identity_fd = _pin_process_identity(
                process, fallback_reap_seconds=self.config.kill_reap_seconds
            )

            if use_pipe:
                output_pipe = process.stdout
                new_reader_thread = threading.Thread(
                    target=self._drain_output,
                    args=(output_pipe, log_fd),
                    name="pymobiledevice3-output-reader",
                    daemon=True,
                )
                try:
                    new_reader_thread.start()
                    reader_thread = new_reader_thread
                    log_fd = None  # The reader thread owns and closes it.
                except Exception as exc:
                    try:
                        os.close(log_fd)
                    except OSError:
                        pass
                    log_fd = None
                    stop_and_notify()
                    raise BackupToolError("cannot start pymobiledevice3 output reader") from exc

            try:
                if self.on_started is not None:
                    self.on_started(process.pid)
            except Exception as exc:
                stop_and_notify()
                raise BackupToolError("cannot persist backup writer process-group identity") from exc

            if pending_signal is not None:
                stop_and_notify()
                raise BackupInterruptedError(
                    f"backup interrupted by signal {pending_signal} during process startup{log_suffix()}"
                )

            started = self.monotonic()
            next_space_check = started
            while True:
                if pending_signal is not None:
                    stop_and_notify()
                    raise BackupInterruptedError(
                        f"backup interrupted by signal {pending_signal}{log_suffix()}"
                    )
                now = self.monotonic()
                if now - started >= self.config.timeout_seconds:
                    stop_and_notify()
                    raise BackupTimeoutError(
                        f"backup exceeded {self.config.timeout_seconds} seconds{log_suffix()}"
                    )
                return_code = process.poll()
                if return_code is not None:
                    if _group_exists(process.pid):
                        stop_process_group(
                            process,
                            graceful_seconds=self.config.graceful_stop_seconds,
                            terminate_seconds=self.config.terminate_seconds,
                            kill_reap_seconds=self.config.kill_reap_seconds,
                            identity_fd=process_identity_fd,
                        )
                    notify_stopped()
                    if pending_signal is not None:
                        raise BackupInterruptedError(
                            f"backup interrupted by signal {pending_signal}{log_suffix()}"
                        )
                    if return_code != 0:
                        raise BackupToolError(
                            f"pymobiledevice3 exited with status {return_code}{log_suffix()}"
                        )
                    return return_code

                if now >= next_space_check:
                    try:
                        free = self.free_space_probe(storage_mount)
                    except Exception as exc:
                        stop_and_notify()
                        raise BackupToolError(
                            f"cannot monitor SSD identity/free space: {exc}{log_suffix()}"
                        ) from exc
                    if free < self.config.min_free_bytes:
                        stop_and_notify()
                        raise LowSpaceError(
                            f"backup stopped below the configured {self.config.min_free_bytes / 1024**3:g} GiB reserve "
                            f"({free} bytes free){log_suffix()}"
                        )
                    next_space_check = now + self.config.space_check_interval_seconds
                remaining = max(0.0, self.config.timeout_seconds - (now - started))
                self.sleeper(min(self.config.poll_interval_seconds, remaining))
        except BaseException:
            # STOPPED is persisted only after the process group is gone and
            # the output pipe has been fully drained.
            stop_and_notify()
            raise
        finally:
            if log_fd is not None:
                try:
                    os.close(log_fd)
                except OSError:
                    pass
            if process_identity_fd is not None:
                os.close(process_identity_fd)
            for signum, previous_handler in previous_handlers.items():
                signal.signal(signum, previous_handler)
